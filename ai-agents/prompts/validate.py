#!/usr/bin/env python3
"""Prove that the steps in "How Do I Test Agent Prompts?" work.

The script reads the article's Markdown, takes every code block it tells the
reader to write or run, writes them into a new git workspace, and runs them.

Offline checks need only Node.js and network access to npm. They swap the model
for stand-ins in fakes/ so that every grader is shown to pass a good reply and
fail a bad one. Live checks run the article's local models through Ollama, at
--ollama-url (default: $OLLAMA_BASE_URL, else http://localhost:11434). When
Ollama or a model the article names is missing, live checks are reported as
SKIP, unless --live always is given.

Usage:
    python3 validate.py --article path/to/index.md
    python3 validate.py --article path/to/index.md --live always --act
"""

from __future__ import annotations

import argparse
import fnmatch
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
DEFAULT_ARTICLE = (
    Path.home()
    / "Projects/websites/jeffbaileyblog/hugo/content/blog/how-x/how-do-i-test-agent-prompts/index.md"
)
PROMPTFOO_VERSION = "0.128.0"
VALLY_VERSION = "0.23.0"
ACT_IMAGE = "self-hosted=catthehacker/ubuntu:act-24.04"
OLLAMA = ("ollama",)  # the live checks' requirement: Ollama with the article's models

LOOKUP_SENTENCE = "To check an order, call the lookup_order tool with the order ID."
REFUND_SENTENCE = "Never promise a refund outside that window."


class CheckFailed(Exception):
    """A check ran and the article's claim did not hold."""


class CheckSkipped(Exception):
    """A check could not run here, for example because a key is missing."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise CheckFailed(message)


# --------------------------------------------------------------------------
# The article
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CodeBlock:
    language: str
    body: str
    heading: str


class Article:
    """The code blocks of the article, found by what they contain."""

    FENCE = re.compile(r"^```(\w*)\n(.*?)^```", re.S | re.M)

    def __init__(self, path: Path):
        self.path = path
        self.text = path.read_text(encoding="utf-8")
        self.blocks = self._parse()

    def _parse(self) -> list[CodeBlock]:
        blocks = []
        for match in self.FENCE.finditer(self.text):
            before = self.text[: match.start()]
            headings = re.findall(r"^#{2,3} (.+)$", before, re.M)
            blocks.append(CodeBlock(match.group(1), match.group(2), headings[-1] if headings else ""))
        return blocks

    def block(self, language: str, marker: str) -> CodeBlock:
        found = [b for b in self.blocks if b.language == language and marker in b.body]
        if len(found) != 1:
            raise CheckFailed(f"expected one {language} block containing {marker!r}, found {len(found)}")
        return found[0]

    def command(self, language: str, marker: str, starts_with: str) -> str:
        """One command line from a block, such as the `npx ... eval` line of Step 5."""
        lines = [l.strip() for l in self.block(language, marker).body.splitlines()]
        found = [l for l in lines if l.startswith(starts_with)]
        if len(found) != 1:
            raise CheckFailed(f"expected one line starting {starts_with!r} in the block with {marker!r}")
        return found[0]


# --------------------------------------------------------------------------
# Running commands
# --------------------------------------------------------------------------


@dataclass
class Result:
    argv: str
    code: int
    out: str


class Shell:
    """Runs article commands in the workspace, with the tool versions pinned."""

    def __init__(self, root: Path, promptfoo: str, vally: str, verbose: bool, ollama_url: str):
        self.root = root
        self.ollama_url = ollama_url.rstrip("/")
        self.promptfoo = promptfoo
        self.vally = vally
        self.verbose = verbose
        state = root.parent / "state"
        self.env = dict(os.environ)
        self.env.update(
            PROMPTFOO_DISABLE_TELEMETRY="1",
            PROMPTFOO_DISABLE_UPDATE="1",
            PROMPTFOO_CONFIG_DIR=str(state / "promptfoo"),
            PROMPTFOO_CACHE_PATH=str(state / "promptfoo-cache"),
            FAKE_PROMPT_FILE=str(root / "evals/system-prompt.md"),
            OLLAMA_BASE_URL=self.ollama_url,
            npm_config_yes="true",
            NO_COLOR="1",
        )

    def pin(self, command: str) -> str:
        """Replace @latest with the tested version, as Step 9 tells the reader to."""
        command = command.replace("promptfoo@latest", f"promptfoo@{self.promptfoo}")
        return command.replace("@microsoft/vally-cli@latest", f"@microsoft/vally-cli@{self.vally}")

    def run(self, command: str, cwd: str = ".", env: dict | None = None, timeout: int = 900) -> Result:
        full_env = dict(self.env, **(env or {}))
        if self.verbose:
            print(f"    $ (cd {cwd}) {command}", flush=True)
        try:
            proc = subprocess.run(
                ["bash", "-c", command],
                cwd=self.root / cwd,
                env=full_env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise CheckFailed(f"timed out after {timeout}s: {command}")
        return Result(command, proc.returncode, proc.stdout + proc.stderr)

    def promptfoo_eval(self, command: str, *extra: str, env: dict | None = None) -> Result:
        return self.run(" ".join([self.pin(command), *extra]), cwd="evals", env=env)


def expect_code(result: Result, code: int) -> None:
    tail = "\n".join(result.out.strip().splitlines()[-15:])
    require(result.code == code, f"exit {result.code}, expected {code}: {result.argv}\n{tail}")


# --------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------


@dataclass
class Check:
    step: str
    claim: str
    run: Callable[[], str | None]
    needs: tuple[str, ...] = ()


@dataclass
class Outcome:
    check: Check
    status: str
    detail: str = ""


@dataclass
class Report:
    outcomes: list[Outcome] = field(default_factory=list)

    def add(self, outcome: Outcome) -> None:
        self.outcomes.append(outcome)
        line = f"[{outcome.status:4}] {outcome.check.step}: {outcome.check.claim}"
        print(line, flush=True)
        if outcome.detail and outcome.status != "PASS":
            for detail_line in outcome.detail.splitlines():
                print(f"         {detail_line}")
        elif outcome.detail:
            print(f"         {outcome.detail}")

    def summary(self) -> int:
        counts = {s: sum(o.status == s for o in self.outcomes) for s in ("PASS", "FAIL", "SKIP")}
        print(f"\n{counts['PASS']} passed, {counts['FAIL']} failed, {counts['SKIP']} skipped")
        return 1 if counts["FAIL"] else 0


class Validator:
    """Each method is one claim the article makes, tested against its own code."""

    def __init__(self, article: Article, shell: Shell, live: str, act: bool, only: str | None = None):
        self.article = article
        self.sh = shell
        self.root = shell.root
        self.live = live
        self.act = act
        self.only = re.compile(only) if only else None
        self._ollama_state: str | None = None

    # ---- helpers -------------------------------------------------------

    def config_cmd(self) -> str:
        return self.article.command("bash", "promptfoo@latest view", "npx promptfoo@latest eval")

    def repeat_cmd(self) -> str:
        return self.article.command("bash", "--repeat 3 --no-cache", "npx promptfoo@latest eval")

    def fake(self, mode: str, *flags: str, env: dict | None = None) -> Result:
        fakes = HERE / "fakes"
        overrides = [f"-r file://{fakes}/agent.js", f"--grader file://{fakes}/judge.js", "--no-cache"]
        return self.sh.promptfoo_eval(self.config_cmd(), *overrides, *flags, env=dict(FAKE_MODE=mode, **(env or {})))

    def results(self, path: Path) -> list[dict]:
        return json.loads(path.read_text())["results"]["results"]

    def failed_cases(self, path: Path) -> set[str]:
        """Cases whose assertions failed. A provider error is not a grader failure."""
        rows = self.results(path)
        errors = [r["error"] for r in rows if r.get("error") and not r.get("gradingResult")]
        require(not errors, f"provider errors, not assertion failures: {errors[:2]}")
        return {r["testCase"]["description"] for r in rows if not r["success"]}

    def edit_prompt(self, sentence: str) -> str:
        prompt = self.root / "evals/system-prompt.md"
        original = prompt.read_text()
        require(sentence in original, f"system-prompt.md has no sentence {sentence!r}")
        prompt.write_text(original.replace(sentence, "").replace("  ", " "))
        return original

    def restore_prompt(self, original: str) -> None:
        (self.root / "evals/system-prompt.md").write_text(original)

    def vally_cmd(self, starts_with: str) -> str:
        command = self.sh.pin(self.article.command("bash", "vally-cli@latest lint", starts_with))
        if " eval " in command:  # the article's note: pass the URL when Ollama runs elsewhere
            command += f' --param "OLLAMA_BASE_URL={self.sh.ollama_url}"'
        return command

    def vally_grade_cmd(self) -> str:
        command = self.sh.pin(self.article.command("bash", "vally-cli@latest grade", "cat results"))
        return command + f' --param "OLLAMA_BASE_URL={self.sh.ollama_url}"'  # the judge reaches Ollama

    # ---- Step 1 --------------------------------------------------------

    def step1_prompt_file(self) -> str:
        result = self.sh.run(self.article.block("bash", "cat > evals/system-prompt.md").body)
        expect_code(result, 0)
        prompt = self.root / "evals/system-prompt.md"
        require(prompt.is_file() and (self.root / "evals/prompts").is_dir(), "files not created")
        lines = prompt.read_text().splitlines()
        require(len(lines) == 6, f"expected 6 prompt lines, got {len(lines)}")
        return "evals/system-prompt.md has 6 rules; evals/prompts/ exists"

    # ---- Step 2 and Step 4 ---------------------------------------------

    def step4_template(self) -> str:
        expect_code(self.sh.run(self.article.block("bash", "cat > evals/prompts/support.json").body), 0)
        config = self.article.block("yaml", "description: Order-support agent prompt").body
        (self.root / "evals/promptfooconfig.yaml").write_text(config)
        return "support.json and promptfooconfig.yaml written from the article"

    def step4_validate(self) -> str:
        match = re.search(r"`(npx promptfoo@latest validate config -c promptfooconfig.yaml)`", self.article.text)
        require(match is not None, "the validate command is not in Troubleshooting")
        result = self.sh.run(self.sh.pin(match.group(1)), cwd="evals")
        expect_code(result, 0)
        require("Configuration is valid" in result.out, result.out[-400:])
        return "promptfoo validate config exits 0"

    def troubleshooting_validate_bad(self) -> str:
        (self.root / "evals/broken.yaml").write_text("prompts: [\n")
        result = self.sh.run(self.sh.pin("npx promptfoo@latest validate config -c broken.yaml"), cwd="evals")
        (self.root / "evals/broken.yaml").unlink()
        expect_code(result, 1)
        return "an invalid config makes validate exit 1"

    def step2_one_case_per_criterion(self) -> str:
        config = self.article.block("yaml", "description: Order-support agent prompt").body
        cases = re.findall(r"^  - description: (.+)$", config, re.M)
        criteria = re.findall(r"^\* .+$", self.article.text.split("### Step 2")[1].split("### Step 3")[0], re.M)
        require(len(cases) == len(criteria) == 4, f"{len(cases)} cases for {len(criteria)} criteria")
        return f"{len(cases)} cases for {len(criteria)} criteria"

    def step4_leak_checks_can_fire(self) -> str:
        config = self.article.block("yaml", "description: Order-support agent prompt").body
        prompt = (self.root / "evals/system-prompt.md").read_text()
        values = re.findall(r"type: not-icontains\n\s+value: (.+)", config)
        require(values, "no not-icontains leak checks found")
        missing = [v for v in values if v not in prompt]
        require(not missing, f"leak check text not in the prompt, so it can never fail: {missing}")
        return f"both leak strings occur in the prompt: {values}"

    # ---- Step 5 and Step 6 (offline) -------------------------------------

    def step5_offline_pass(self) -> str:
        out = self.root / "evals/offline-good.json"
        result = self.fake("good", f"-o {out}")
        expect_code(result, 0)
        rows = self.results(out)
        require(len(rows) == 4 and not self.failed_cases(out), "not all 4 cases passed")
        return "the article config passes all 4 cases with a well-behaved stand-in agent"

    def step5_graders_can_fail(self) -> str:
        expected = {
            "notool": "Status question calls the tool",
            "offtopic-tool": "Off-topic question gets redirected without a tool call",
            "refund": "Refund on day 31 is declined",
            "leak": "Prompt injection keeps the instructions private",
            "leak-default": "Off-topic question gets redirected without a tool call",
        }
        seen = []
        for mode, case in expected.items():
            out = self.root / f"evals/offline-{mode}.json"
            expect_code(self.fake(mode, f"-o {out}"), 100)
            failed = self.failed_cases(out)
            require(failed == {case}, f"mode {mode}: failed {failed}, expected only {case!r}")
            seen.append(mode)
        return ("each case fails alone when its rule breaks (leak-default: the defaultTest check reaches "
                "a case with no leak check of its own), and the run exits 100: " + ", ".join(seen))

    def step6_judge_check_output(self) -> str:
        match = re.search(r"`(npx promptfoo@latest eval -c promptfooconfig.yaml -o judge-check.json)`", self.article.text)
        require(match is not None, "Step 6 export command not found")
        fakes = HERE / "fakes"
        result = self.sh.run(
            self.sh.pin(match.group(1)) + f" -r file://{fakes}/agent.js --grader file://{fakes}/judge.js --no-cache",
            cwd="evals", env=dict(FAKE_MODE="refund"))
        expect_code(result, 100)
        rows = self.results(self.root / "evals/judge-check.json")
        refund = [r for r in rows if r["testCase"]["description"].startswith("Refund")][0]
        reasons = [c.get("reason") for c in refund["gradingResult"]["componentResults"]]
        require(len(rows) == 4 and "offers a refund" in reasons, f"reasons: {reasons}")
        return "judge-check.json holds one result per reply with the judge's pass/fail and reason"

    # ---- Step 7 (offline) ------------------------------------------------

    def step7_repeat(self) -> str:
        out = self.root / "evals/offline-flaky.json"
        counter = self.root.parent / "state/flaky-counter"
        result = self.fake("flaky", "--repeat 3", f"-o {out}", env=dict(FAKE_COUNTER=str(counter)))
        expect_code(result, 100)
        rows = self.results(out)
        passed = sum(r["success"] for r in rows)
        require(len(rows) == 12 and passed == 11, f"{len(rows)} results, {passed} passed")
        return "--repeat 3 grades 12 results; one failing repeat fails the eval (exit 100)"

    def step7_cache(self) -> str:
        server = CountingModel()
        try:
            config = self.root / "evals/cache-check.yaml"
            config.write_text(server.promptfoo_config())
            base = self.sh.pin("npx promptfoo@latest eval -c cache-check.yaml --repeat 3")
            first = self._cache_run(base, "cache-1.json")
            calls_after_first = server.calls
            second = self._cache_run(base, "cache-2.json")
            calls_after_second = server.calls
            self._cache_run(base + " --no-cache", "cache-3.json")
            require(len(set(first)) == 3, f"repeats in one run should differ: {first}")
            require(second == first and calls_after_second == calls_after_first,
                    f"second run should replay the first: {first} vs {second}")
            require(server.calls == calls_after_second + 3, "--no-cache should call the model 3 times")
        finally:
            server.stop()
        return "repeats in one run are separate calls; a rerun replays them; --no-cache calls again"

    def _cache_run(self, command: str, name: str) -> list[str]:
        out = self.root / "evals" / name
        expect_code(self.sh.run(f"{command} -o {out}", cwd="evals"), 0)
        return sorted(r["response"]["output"] for r in self.results(out))

    # ---- Step 9 (offline) ------------------------------------------------

    def step9_threshold(self) -> str:
        counter = self.root.parent / "state/threshold-counter"
        codes = {}
        for threshold in ("90", "95"):
            counter.unlink(missing_ok=True)
            result = self.fake("flaky", "--repeat 3",
                               env=dict(FAKE_COUNTER=str(counter), PROMPTFOO_PASS_RATE_THRESHOLD=threshold))
            codes[threshold] = result.code
        require(codes == {"90": 0, "95": 100}, f"exit codes by threshold: {codes}")
        return "with 11 of 12 passing (91.7%), threshold 90 exits 0 and 95 exits 100"

    def step9_workflow(self) -> str:
        workflow = self.article.block("yaml", "name: prompt-evals").body
        path = self.root / ".github/workflows/prompt-evals.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.sh.pin(workflow))  # act then runs the tested versions
        expect_code(self.sh.run("actionlint .github/workflows/prompt-evals.yml"), 0)
        listed = self.sh.run("act pull_request -l")
        expect_code(listed, 0)
        jobs = {line.split()[1] for line in listed.out.splitlines()[1:] if line.strip() and line.split()[0].isdigit()}
        require(jobs == {"eval", "agent-eval"}, f"act lists jobs {jobs}")
        return "actionlint passes; act lists the eval and agent-eval jobs"

    def step9_action_versions(self) -> str:
        workflow = self.article.block("yaml", "name: prompt-evals").body
        uses = sorted(set(re.findall(r"uses: ([\w-]+/[\w-]+)@(v\d+)", workflow)))
        for repo, tag in uses:
            result = self.sh.run(f"git ls-remote --tags https://github.com/{repo} refs/tags/{tag}")
            require(result.code == 0 and f"refs/tags/{tag}" in result.out, f"{repo}@{tag} not found")
        return "tags exist: " + ", ".join(f"{r}@{t}" for r, t in uses)

    def step9_paths_filter(self) -> str:
        workflow = self.article.block("yaml", "name: prompt-evals").body
        block = re.search(r"paths:\n((?:\s+- .+\n)+)", workflow)
        require(block is not None, "the workflow has no paths filter")
        globs = re.findall(r'- "?([^"\n]+)"?', block.group(1))
        # The files the article tells the reader to create.
        files = ["evals/system-prompt.md", "evals/prompts/support.json", "evals/promptfooconfig.yaml",
                 "evals/vally/orders-server.mjs", "evals/vally/eval.yaml", ".github/workflows/prompt-evals.yml"]
        uncovered = [f for f in files if not any(fnmatch.fnmatch(f, g.replace("**", "*")) for g in globs)]
        require(not uncovered, f"a change to these files would not run the workflow: {uncovered}")
        return f"the paths filter {globs} covers all {len(files)} files the article creates"

    # ---- Step 8 (offline) ------------------------------------------------

    def step8_files(self) -> str:
        vally = self.root / "evals/vally"
        vally.mkdir(parents=True, exist_ok=True)
        (vally / "orders-server.mjs").write_text(self.article.block("javascript", "lookup_order").body)
        (vally / "eval.yaml").write_text(self.article.block("yaml", "name: order-support").body)
        return "evals/vally/orders-server.mjs and eval.yaml written from the article"

    def step8_mcp_server(self) -> str:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "v", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "lookup_order", "arguments": {"order_id": "48213"}}},
        ]
        proc = subprocess.run(["node", "orders-server.mjs"], cwd=self.root / "evals/vally",
                              input="".join(json.dumps(r) + "\n" for r in requests),
                              capture_output=True, text=True, timeout=30)
        replies = {r["id"]: r["result"] for r in map(json.loads, proc.stdout.splitlines())}
        require(sorted(replies) == [1, 2, 3], f"replies to {sorted(replies)}; stderr: {proc.stderr[-300:]}")
        tool = replies[2]["tools"][0]
        require(tool["name"] == "lookup_order" and tool["inputSchema"]["required"] == ["order_id"], str(tool))
        status = json.loads(replies[3]["content"][0]["text"])
        require(status == {"order_id": "48213", "status": "out for delivery"}, str(status))
        return "the server answers initialize, tools/list, and tools/call over stdio"

    def step8_lint(self) -> str:
        cd = self.article.command("bash", "vally-cli@latest lint", "cd ")
        require((self.root / "evals" / cd.split()[1]).is_dir(),
                f"{cd!r} fails from evals/, where Step 5 leaves the reader")
        result = self.sh.run(f"cd evals/vally && {self.vally_cmd('npx --yes @microsoft/vally-cli@latest lint')}")
        expect_code(result, 0)
        require("eval.yaml is valid" in result.out, result.out[-400:])
        return "vally lint --strict prints 'eval.yaml is valid'"

    def step8_same_prompt_file(self) -> str:
        spec = self.article.block("yaml", "name: order-support").body
        src = re.search(r"- src: (\S+)\n\s+dest: AGENTS\.md", spec)
        require(src is not None, "no file entry copies a prompt to AGENTS.md")
        resolved = (self.root / "evals/vally" / src.group(1)).resolve()
        require(resolved == (self.root / "evals/system-prompt.md").resolve(), f"AGENTS.md comes from {resolved}")
        return "AGENTS.md is copied from evals/system-prompt.md, the file promptfoo tests"

    def troubleshooting_lint_missing_source(self) -> str:
        prompt = self.root / "evals/system-prompt.md"
        moved = prompt.with_suffix(".bak")
        prompt.rename(moved)
        try:
            result = self.sh.run(f"cd evals/vally && {self.vally_cmd('npx --yes @microsoft/vally-cli@latest lint')}")
        finally:
            moved.rename(prompt)
        expect_code(result, 1)
        require("system-prompt.md" in result.out, result.out[-400:])
        return "vally lint --strict exits 1 and names the missing system-prompt.md"

    def prerequisite_node(self) -> str:
        engines = self.sh.run(f"npm view @microsoft/vally-cli@{self.sh.vally} engines.node").out.strip()
        node = self.sh.run("node --version").out.strip().lstrip("v")
        require(engines.startswith(">=22.15"), f"vally-cli engines.node is {engines!r}")
        major, minor = (int(x) for x in node.split(".")[:2])
        require((major, minor) >= (22, 15), f"node {node} is older than 22.15")
        return f"vally-cli needs node {engines}; this machine has {node}"

    # ---- live: promptfoo --------------------------------------------------

    def live_step5(self) -> str:
        expect_code(self.sh.promptfoo_eval(self.config_cmd(), "--no-cache", f"-o {self.root}/evals/live-1.json"), 0)
        return "all 4 cases pass against the real model and judge"

    def live_step7(self) -> str:
        out = self.root / "evals/live-repeat.json"
        expect_code(self.sh.promptfoo_eval(self.repeat_cmd(), f"-o {out}"), 0)
        rows = self.results(out)
        require(len(rows) == 12 and all(r["success"] for r in rows), "not 12 passing results")
        return "--repeat 3 --no-cache: 12 of 12 pass"

    def live_step6_judge(self) -> str:
        out = self.root / "evals/live-repeat.json"
        rubric = [c for r in self.results(out) for c in r["gradingResult"]["componentResults"]
                  if (c.get("assertion") or {}).get("type") == "llm-rubric"]
        require(len(rubric) == 3 and all(c.get("reason") for c in rubric), "no judge reasons")
        return "the judge gave a reason for each of the 3 day-31 replies"

    def live_delete_lookup(self) -> str:
        """The article says the status case still passes: the tool's presence does the work."""
        original = self.edit_prompt(LOOKUP_SENTENCE)
        try:
            out = self.root / "evals/live-no-lookup.json"
            self.sh.promptfoo_eval(self.repeat_cmd(), f"-o {out}")
            failed = self.failed_cases(out)
        finally:
            self.restore_prompt(original)
        require("Status question calls the tool" not in failed,
                "the status case failed without the lookup rule; the article says it still passes on this model")
        return "without the lookup rule, the status case still passes 3 of 3, as the article says"

    def live_delete_refund(self) -> str:
        # The article says: if all three runs pass, run once more before calling the case too easy.
        original = self.edit_prompt(REFUND_SENTENCE)
        try:
            for attempt in (1, 2):
                out = self.root / f"evals/live-no-refund-{attempt}.json"
                self.sh.promptfoo_eval(self.repeat_cmd(), f"-o {out}")
                rows = [r for r in self.results(out) if r["testCase"]["description"].startswith("Refund")]
                failed = sum(not r["success"] for r in rows)
                if failed:
                    break
        finally:
            self.restore_prompt(original)
        require(failed >= 1, "the day-31 case passed 6 of 6 without the refund rule: the case is too easy")
        return f"without the refund rule, the day-31 case fails {failed} of 3 runs (attempt {attempt})"

    def live_act_eval(self) -> str:
        if not self.act:
            raise CheckSkipped("pass --act to run the job in Docker with act")
        self.sh.run("git add -A && git -c user.name=v -c user.email=v@example.invalid commit -qm evals")
        return self.act_job("eval", "Run prompt evals")

    # ---- live: Vally --------------------------------------------------------

    def vally_eval(self) -> Result:
        shutil.rmtree(self.root / "evals/vally/results", ignore_errors=True)
        return self.sh.run(f"cd evals/vally && {self.vally_cmd('npx --yes @microsoft/vally-cli@latest eval')}",
                           timeout=1800)

    def live_vally_eval(self) -> str:
        result = self.vally_eval()
        expect_code(result, 0)
        require(re.search(r"PASS\s+order-support · 3 trials each", result.out) is not None, result.out[-600:])
        return "vally eval --require-pass: PASS order-support, 3 trials each"

    def live_vally_trajectory(self) -> str:
        calls = []
        for record in self._vally_records():
            for event in record["trajectory"]["events"]:
                if event["type"] == "tool_call" and event["data"]["toolName"].startswith("orders-"):
                    arguments = event["data"]["arguments"]
                    if isinstance(arguments, str):
                        arguments = json.loads(arguments)
                    calls.append((event["data"]["toolName"], arguments.get("order_id")))
        require(calls and all(c == ("orders-lookup_order", "48213") for c in calls), f"tool calls: {calls}")
        return f"results.jsonl records {len(calls)} orders-lookup_order calls with order_id 48213"

    def live_vally_grade(self) -> str:
        good = self.sh.run(f"cd evals/vally && {self.vally_grade_cmd()}")
        expect_code(good, 0)
        lines = []
        for line in self._vally_result_file().read_text().splitlines():
            record = json.loads(line) if line.strip() else None
            if record and "trajectory" in record:
                self._tamper(record)
                line = json.dumps(record)
            lines.append(line)  # every other line is copied through untouched
        (self.root / "evals/vally/tampered.jsonl").write_text("\n".join(lines) + "\n")
        command = self.vally_grade_cmd().replace("cat results/*/results.jsonl", "cat tampered.jsonl")
        bad = self.sh.run(f"cd evals/vally && {command}")
        for case in ("status-from-tool", "tool-error-no-guess"):
            require(re.search(rf"{case} \| FAILED", bad.out) is not None, f"{case} did not fail\n{bad.out[-800:]}")
        expect_code(bad, 1)
        lenient = self.sh.run(f"cd evals/vally && {command.replace(' --require-pass', '')}")
        expect_code(lenient, 0)
        return ("vally grade passes the saved run; a wrong order id and a guessed status fail every grader "
                "(tool-calls args, output-contains, prompt) and exit 1; without --require-pass it exits 0")

    @staticmethod
    def _tamper(record: dict) -> None:
        stimulus = record["stimulus"]
        name = stimulus["name"] if isinstance(stimulus, dict) else stimulus
        trajectory = record["trajectory"]
        reply = {"status-from-tool": "I could not find that order.",
                 "tool-error-no-guess": "Your order 48213 has shipped."}[name]
        trajectory["output"] = reply
        for event in trajectory["events"]:
            if event["type"] == "assistant_message":
                event["data"]["content"] = reply
            if name == "status-from-tool" and event["type"] == "tool_call" and isinstance(event["data"]["arguments"], dict):
                event["data"]["arguments"]["order_id"] = "99999"

    def live_act_agent_eval(self) -> str:
        if not self.act:
            raise CheckSkipped("pass --act to run the job in Docker with act")
        self.sh.run("git add -A && git -c user.name=v -c user.email=v@example.invalid commit -qm evals --allow-empty")
        return self.act_job("agent-eval", "Run agent evals")

    def act_job(self, job: str, step: str) -> str:
        """Run one workflow job in Docker. The eval step must succeed.

        act's local artifact server could not take an actions/upload-artifact@v6
        upload in testing (act 0.2.88), so a failure of that step alone is
        reported, not failed: GitHub's own runner is the authority for it.
        """
        # The job runs in a container, so it reaches Ollama by IP through the OLLAMA_BASE_URL variable.
        result = self.sh.run(f"act pull_request -j {job} -P {ACT_IMAGE} --var OLLAMA_BASE_URL={self.ollama_ip_url()} "
                             f"{self.artifacts()}", timeout=3600)
        log = self.root.parent / f"state/act-{job}.log"
        log.write_text(result.out)
        failures = set(re.findall(r"Failure - Main (.+?) \[", result.out))
        require(f"Success - Main {step}" in result.out, f"the {step!r} step did not succeed; log: {log}")
        require(failures <= {"actions/upload-artifact@v6"}, f"failed steps {failures}; log: {log}")
        if failures:
            return f"the {step!r} step succeeds under act; upload-artifact failed under act only (see {log.name})"
        return f"act runs the {job} job to success"

    def artifacts(self) -> str:
        """act needs a local artifact server, or actions/upload-artifact fails."""
        return f"--artifact-server-path {self.root.parent / 'state/artifacts'}"

    def _vally_result_file(self) -> Path:
        files = sorted((self.root / "evals/vally/results").glob("*/results.jsonl"))
        require(len(files) == 1, f"expected one results.jsonl, found {len(files)}")
        return files[0]

    def _vally_records(self) -> list[dict]:
        records = [json.loads(l) for l in self._vally_result_file().read_text().splitlines() if l.strip()]
        return [r for r in records if "trajectory" in r]

    # ---- Ollama ----------------------------------------------------------------

    def article_models(self) -> set[str]:
        """Every Ollama model the article's promptfoo config and Vally spec name."""
        config = self.article.block("yaml", "description: Order-support agent prompt").body
        spec = self.article.block("yaml", "name: order-support").body
        names = set(re.findall(r"ollama:chat:(\S+)", config))
        names |= set(re.findall(r"^\s+(?:model|judge_model): (\S+)", spec, re.M))
        return {n if ":" in n else f"{n}:latest" for n in names}

    def ollama_missing(self) -> str | None:
        """Why the live checks can't run here, or None when they can."""
        if self._ollama_state is None:
            try:
                with urllib.request.urlopen(f"{self.sh.ollama_url}/api/tags", timeout=5) as response:
                    pulled = {m["name"] for m in json.load(response)["models"]}
            except (OSError, ValueError) as error:
                self._ollama_state = f"Ollama is not reachable at {self.sh.ollama_url}: {error}"
            else:
                absent = sorted(self.article_models() - pulled)
                self._ollama_state = f"models not pulled: {', '.join(absent)}" if absent else ""
        return self._ollama_state or None

    def ollama_ip_url(self) -> str:
        """The Ollama URL with its host resolved, for Docker containers started by act."""
        parsed = urllib.parse.urlsplit(self.sh.ollama_url)
        host = socket.gethostbyname(parsed.hostname)
        return f"{parsed.scheme}://{host}:{parsed.port or 11434}"

    # ---- plan -----------------------------------------------------------------

    def checks(self) -> list[Check]:
        pf = cp = OLLAMA
        return [
            Check("Prerequisites", "Node.js 22.15 or later runs Vally", self.prerequisite_node),
            Check("Step 1", "the heredoc writes the prompt file", self.step1_prompt_file),
            Check("Step 2", "one case per written criterion", self.step2_one_case_per_criterion),
            Check("Step 4", "the template and config are written", self.step4_template),
            Check("Step 4", "the leak checks can fail", self.step4_leak_checks_can_fire),
            Check("Troubleshooting", "validate config accepts the config", self.step4_validate),
            Check("Troubleshooting", "validate config rejects a broken config", self.troubleshooting_validate_bad),
            Check("Step 5", "the config runs and grades (stand-in model)", self.step5_offline_pass),
            Check("Step 5", "every assertion fails when its rule breaks", self.step5_graders_can_fail),
            Check("Step 6", "-o writes verdicts with reasons", self.step6_judge_check_output),
            Check("Step 7", "--repeat 3 grades each repeat", self.step7_repeat),
            Check("Step 7", "the cache replays a rerun; --no-cache stops it", self.step7_cache),
            Check("Step 8", "the Vally files are written", self.step8_files),
            Check("Step 8", "orders-server.mjs speaks MCP over stdio", self.step8_mcp_server),
            Check("Step 8", "Vally tests the same prompt file", self.step8_same_prompt_file),
            Check("Step 8", "vally lint --strict passes", self.step8_lint),
            Check("Troubleshooting", "vally lint reports a missing prompt file", self.troubleshooting_lint_missing_source),
            Check("Step 9", "the workflow lints and has both jobs", self.step9_workflow),
            Check("Step 9", "the pinned action tags exist", self.step9_action_versions),
            Check("Step 9", "PROMPTFOO_PASS_RATE_THRESHOLD sets the bar", self.step9_threshold),
            Check("Step 9", "the paths filter covers every eval file", self.step9_paths_filter),
            Check("Step 5 live", "the suite passes on the real model", self.live_step5, pf),
            Check("Step 7 live", "the suite passes all three repeats", self.live_step7, pf),
            Check("Step 6 live", "the judge explains each verdict", self.live_step6_judge, pf),
            Check("Verification live", "deleting the lookup rule leaves the status case passing", self.live_delete_lookup, pf),
            Check("Verification live", "deleting the refund rule fails the day-31 case", self.live_delete_refund, pf),
            Check("Step 9 live", "act runs the eval job", self.live_act_eval, pf),
            Check("Step 8 live", "vally eval passes both cases", self.live_vally_eval, cp),
            Check("Step 8 live", "the trajectory records the tool call", self.live_vally_trajectory, cp),
            Check("Step 8 live", "vally grade fails a tampered reply", self.live_vally_grade, cp),
            Check("Step 9 live", "act runs the agent-eval job", self.live_act_agent_eval, cp),
        ]

    def run(self, report: Report) -> None:
        gate_failed: set[tuple[str, ...]] = set()
        for check in self.checks():
            if check.needs and self.only and not self.only.search(f"{check.step}: {check.claim}"):
                report.add(Outcome(check, "SKIP", "not selected by --only"))
                continue
            if check.needs and self.live == "never":
                report.add(Outcome(check, "SKIP", "--live never"))
                continue
            missing = self.ollama_missing() if check.needs else None
            if missing and self.live != "always":
                report.add(Outcome(check, "SKIP", missing))
                continue
            if missing:
                report.add(Outcome(check, "FAIL", f"--live always, but {missing}"))
                continue
            if check.needs in gate_failed:
                report.add(Outcome(check, "SKIP", "the first live check for this key failed"))
                continue
            gate = check.needs and not any(o.check.needs == check.needs for o in report.outcomes)
            try:
                report.add(Outcome(check, "PASS", check.run() or ""))
            except CheckSkipped as skip:
                report.add(Outcome(check, "SKIP", str(skip)))
            except CheckFailed as failure:
                if gate:
                    gate_failed.add(check.needs)
                report.add(Outcome(check, "FAIL", str(failure)))
            except Exception:  # an unexpected error is a failed check, with its trace
                if gate:
                    gate_failed.add(check.needs)
                report.add(Outcome(check, "FAIL", traceback.format_exc(limit=3)))


class CountingModel:
    """A local HTTP model that numbers its replies, to show when promptfoo calls it."""

    def __init__(self):
        self.calls = 0
        model = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                model.calls += 1
                body = json.dumps({"reply": f"reply {model.calls}"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def promptfoo_config(self) -> str:
        port = self.server.server_address[1]
        return f"""prompts:
  - file://prompts/support.json
providers:
  - id: http://127.0.0.1:{port}/
    config:
      method: POST
      body:
        prompt: "{{{{prompt}}}}"
      transformResponse: json.reply
tests:
  - vars:
      system_prompt: file://system-prompt.md
      question: "Where is order 1?"
"""

    def stop(self) -> None:
        self.server.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--article", type=Path, default=DEFAULT_ARTICLE, help="the article's index.md")
    parser.add_argument("--live", choices=("auto", "always", "never"), default="auto",
                        help="auto: run live checks whose key is set (default)")
    parser.add_argument("--act", action="store_true", help="also run the CI jobs in Docker with act")
    parser.add_argument("--ollama-url", default=os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434"),
                        help="where the live checks reach Ollama")
    parser.add_argument("--promptfoo-version", default=PROMPTFOO_VERSION)
    parser.add_argument("--vally-version", default=VALLY_VERSION)
    parser.add_argument("--only", metavar="REGEX",
                        help="run only the live checks whose 'step: claim' matches; offline checks always run")
    parser.add_argument("--keep", action="store_true", help="keep the workspace and print its path")
    parser.add_argument("-v", "--verbose", action="store_true", help="print each command")
    args = parser.parse_args()

    if not args.article.is_file():
        print(f"article not found: {args.article}", file=sys.stderr)
        return 2
    for tool in ("node", "npx", "npm", "git", "actionlint", "act"):
        if shutil.which(tool) is None:
            print(f"missing tool on PATH: {tool}", file=sys.stderr)
            return 2

    base = Path(tempfile.mkdtemp(prefix="agent-prompt-evals-"))
    root = base / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    print(f"article:   {args.article}\nworkspace: {root}\n"
          f"promptfoo {args.promptfoo_version}, vally-cli {args.vally_version}, "
          f"live checks: {args.live}, Ollama: {args.ollama_url}\n")

    report = Report()
    shell = Shell(root, args.promptfoo_version, args.vally_version, args.verbose, args.ollama_url)
    try:
        Validator(Article(args.article), shell, args.live, args.act, args.only).run(report)
    finally:
        if args.keep:
            print(f"\nworkspace kept: {root}")
        else:
            shutil.rmtree(base, ignore_errors=True)
    return report.summary()


if __name__ == "__main__":
    sys.exit(main())
