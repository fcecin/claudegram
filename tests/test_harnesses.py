"""Multi-harness tests: model/harness resolution, effort alignment, NDJSON event
translation for Codex / Agy / DeepSeek (dsh), real subprocess lifecycle (stdin,
resume-fallback, interrupt, stuck-timeout, per-session kill), MultiHarnessController
switching & per-harness session persistence, and Telegram `bot` commands."""

import asyncio
import json
import os
import pathlib
import sys
import tempfile
import types

import bot
import claude_driver
import harness_drivers as hd
from tests.fakes import FakeBot, clear_flags


def _ctx(fb):
    return types.SimpleNamespace(bot=fb)


# ---------------------------------------------------------------------------
# 1. Model & harness specification resolution
# ---------------------------------------------------------------------------

def test_resolve_model_spec_across_all_four_harnesses():
    # Claude aliases & concrete ids
    assert hd.resolve_model_spec("opus") == ("claude", "opus")
    assert hd.resolve_model_spec("fable") == ("claude", "fable")
    assert hd.resolve_model_spec("claude-opus-5-5") == ("claude", "claude-opus-5-5")
    assert hd.resolve_model_spec("claude") == ("claude", None)
    assert hd.resolve_model_spec("claude:sonnet") == ("claude", "sonnet")
    assert hd.resolve_model_spec("claude:default") == ("claude", None)

    # Codex aliases & concrete ids
    assert hd.resolve_model_spec("codex") == ("codex", None)
    assert hd.resolve_model_spec("openai") == ("codex", None)
    assert hd.resolve_model_spec("gpt-6.3-astra") == ("codex", "gpt-6.3-astra")
    assert hd.resolve_model_spec("gpt-6-luna") == ("codex", "gpt-6-luna")
    assert hd.resolve_model_spec("o3-mini") == ("codex", "o3-mini")
    assert hd.resolve_model_spec("codex:gpt-6.2-sol") == ("codex", "gpt-6.2-sol")
    assert hd.resolve_model_spec("codex default") == ("codex", None)
    h, m = hd.resolve_model_spec("astra")
    assert h == "codex" and m.endswith("-astra"), (h, m)
    h, m = hd.resolve_model_spec("codex luna")
    assert h == "codex" and m.endswith("-luna"), (h, m)

    # Agy aliases & concrete ids (including Claude-through-Agy disambiguation!)
    assert hd.resolve_model_spec("agy") == ("agy", None)
    assert hd.resolve_model_spec("antigravity") == ("agy", None)
    assert hd.resolve_model_spec("neon") == ("agy", "neon")
    assert hd.resolve_model_spec("carbon") == ("agy", "carbon")
    assert hd.resolve_model_spec("helium") == ("agy", "helium")
    assert hd.resolve_model_spec("hydrogen") == ("agy", "hydrogen")
    assert hd.resolve_model_spec("orchestrator") == ("agy", "gemini-pro-orchestrator-neon")
    assert hd.resolve_model_spec("orch") == ("agy", "gemini-pro-orchestrator-neon")
    assert hd.resolve_model_spec("gemini-4-neon-xhigh") == ("agy", "gemini-4-neon-xhigh")
    assert hd.resolve_model_spec("agy:claude-opus-5-5-high") == ("agy", "claude-opus-5-5-high")
    assert hd.resolve_model_spec("agy neon") == ("agy", "neon")
    # Suffixed Claude model id from `agy models` routes to agy; bare claude-opus-5-5 stays claude.
    assert hd.resolve_model_spec("claude-opus-5-5-high", claude_ids={"claude-opus-5-5"}) == ("agy", "claude-opus-5-5-high")
    assert hd.resolve_model_spec("claude-opus-5-5", claude_ids={"claude-opus-5-5"}) == ("claude", "claude-opus-5-5")

    # DeepSeek (`dsk` / `dsh`) aliases & concrete ids
    assert hd.resolve_model_spec("dsk") == ("dsk", None)
    assert hd.resolve_model_spec("dsh") == ("dsk", None)
    assert hd.resolve_model_spec("deepseek") == ("dsk", None)
    assert hd.resolve_model_spec("deepseek-flash") == ("dsk", "deepseek-flash")
    assert hd.resolve_model_spec("deepseek-v4-pro") == ("dsk", "deepseek-v4-pro")
    assert hd.resolve_model_spec("deepseek-pro") == ("dsk", "deepseek-v4-pro")
    assert hd.resolve_model_spec("dsk-pro") == ("dsk", "deepseek-v4-pro")
    assert hd.resolve_model_spec("dsk:pro") == ("dsk", "deepseek-v4-pro")
    assert hd.resolve_model_spec("deepseek flash") == ("dsk", "deepseek-flash")
    assert hd.resolve_model_spec("dsk:default") == ("dsk", None)

    # Reset respects default_harness; bogus returns None
    assert hd.resolve_model_spec("default", default_harness="codex") == ("codex", None)
    assert hd.resolve_model_spec("not-a-real-model") is None


def test_agy_model_effort_alignment_and_output_parsing():
    known = {m for m, _ in hd._AGY_FALLBACK_MODELS}
    # Family aliases align to requested effort and clamp cleanly.
    assert hd.agy_align_model_effort("neon", "high", known_ids=known) == ("gemini-4-neon-high", "high")
    assert hd.agy_align_model_effort("neon", "max", known_ids=known) == ("gemini-4-neon-xhigh", "xhigh")
    assert hd.agy_align_model_effort("carbon", "xhigh", known_ids=known) == ("gemini-4-carbon-high", "high")
    assert hd.agy_align_model_effort("carbon", "max", known_ids=known) == ("gemini-4-carbon-high", "high")
    assert hd.agy_align_model_effort("helium", "low", known_ids=known) == ("gemini-helium-low", "low")
    assert hd.agy_align_model_effort("orchestrator", "high", known_ids=known) == ("gemini-pro-orchestrator-neon", "high")
    # Explicit suffixed pick preserves its suffix when prefer_model_suffix=True.
    assert hd.agy_align_model_effort(
        "gemini-4-neon-xhigh", "high", prefer_model_suffix=True, known_ids=known
    ) == ("gemini-4-neon-xhigh", "xhigh")
    # Changing effort afterwards realigns the suffix.
    assert hd.agy_align_model_effort(
        "gemini-4-neon-xhigh", "low", prefer_model_suffix=False, known_ids=known
    ) == ("gemini-4-neon-low", "low")
    # Parser strips spinner CRs and parses table rows.
    raw = "\r⠋ Fetching available models...\rgemini-4-neon-high            Gemini Neon (High)\n" \
          "claude-opus-5-5-high          Claude Opus 5.5 (High)\n"
    assert hd.parse_agy_models_output(raw) == [
        ("gemini-4-neon-high", "Gemini Neon (High)"),
        ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ]


def test_dsk_effort_clamping_and_patch_yaml():
    assert hd.dsk_clamp_effort("low") == "low"
    assert hd.dsk_clamp_effort("medium") == "high"
    assert hd.dsk_clamp_effort("high") == "high"
    assert hd.dsk_clamp_effort("xhigh") == "max"
    assert hd.dsk_clamp_effort("max") == "max"
    assert hd.dsk_clamp_effort("off") == "off"

    td = tempfile.mkdtemp(prefix="cg-dsh-patch-test-")
    c = hd.DshController(td, f"{td}/s.id", model="deepseek-v4-pro", effort="max")
    yml = c._build_patch_yaml("deepseek-v4-pro", "max")
    assert "id: credentials" in yml and "disabled: false" in yml
    assert '"deepseek-v4-pro"' in yml and '"max"' in yml


def test_codex_prepare_turn_builds_exec_resume_and_attaches_images():
    td = tempfile.mkdtemp(prefix="cg-cdx-prep-")
    img = pathlib.Path(td) / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    orig_resolve = hd.resolve_binary
    hd.resolve_binary = lambda name: "/fake/bin/codex"
    try:
        c = hd.CodexController(td, f"{td}/s.id", model="gpt-6-luna", effort="high")
        prompt = f"[The user sent an image, saved at {img}. Caption: check this]\nView it."
        argv, stdin_b, env, temps = c._prepare_turn(prompt, resume_id=None)
        assert argv[:3] == ["/fake/bin/codex", "exec", "--json"]
        assert "--dangerously-bypass-approvals-and-sandbox" in argv
        assert "--skip-git-repo-check" in argv
        assert "-m" in argv and "gpt-6-luna" in argv
        assert "-i" in argv and str(img) in argv
        assert "-C" in argv and argv[-1] == "-"
        assert stdin_b == prompt.encode("utf-8")
        assert "/fake/bin" in env["PATH"].split(os.pathsep)
        assert temps == []

        argv2, _, _, _ = c._prepare_turn("follow up", resume_id="thread-abc")
        assert argv2[:4] == ["/fake/bin/codex", "exec", "resume", "--json"]
        assert "-C" not in argv2
        assert argv2[-2:] == ["thread-abc", "-"]
    finally:
        hd.resolve_binary = orig_resolve


def test_agy_prepare_turn_uses_stream_json_and_slash_special_case():
    td = tempfile.mkdtemp(prefix="cg-agy-prep-")
    orig_resolve = hd.resolve_binary
    hd.resolve_binary = lambda name: "/fake/bin/agy"
    old_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "parent-should-be-stripped"
    try:
        c = hd.AgyController(td, f"{td}/s.id", model="neon", effort="xhigh")
        argv, stdin_b, env, _ = c._prepare_turn("hello agy", resume_id="cid-123")
        assert "--no-server" in argv
        assert "--dangerously-skip-permissions" in argv
        assert "--resume" in argv and "cid-123" in argv
        assert "--input-format" in argv and "stream-json" in argv
        assert "--model" in argv and "gemini-4-neon-xhigh" in argv
        assert "ANTIGRAVITY_CONVERSATION_ID" not in env
        msg = json.loads(stdin_b.decode("utf-8"))
        assert msg == {"event": "user", "message": {"role": "user", "content": "hello agy"}}

        # Raw /compact must use --print=/compact instead of --input-format stream-json.
        argv_c, stdin_c, _, _ = c._prepare_turn("/compact", resume_id="cid-123")
        assert "--input-format" not in argv_c
        assert "--print=/compact" in argv_c
        assert stdin_c is None
    finally:
        hd.resolve_binary = orig_resolve
        if old_cid is None:
            os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        else:
            os.environ["ANTIGRAVITY_CONVERSATION_ID"] = old_cid


# ---------------------------------------------------------------------------
# 2. NDJSON event translation into SegmentRenderer (Codex, Agy, DSH)
# ---------------------------------------------------------------------------

async def test_codex_jsonl_events_drive_renderer_and_ignore_deprecation_notices():
    td = tempfile.mkdtemp(prefix="cg-cdx-ev-")
    c = hd.CodexController(td, f"{td}/s.id", model="gpt-6-luna", effort="low")
    fb = FakeBot()
    r = bot.SegmentRenderer(fb, 1, None, "🤖 Codex is working…", controller=c)
    await r.start()
    state = c._new_turn_state()
    events = [
        {"type": "thread.started", "thread_id": "01a29999-codex-thread"},
        {"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": "deprecated warning"}},
        {"type": "turn.started"},
        {"type": "item.started", "item": {"id": "item_1", "type": "command_execution", "command": "echo ok"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution", "command": "echo ok", "aggregated_output": "ok\n", "exit_code": 0, "status": "completed"}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "file_change", "changes": [{"path": "a.py"}], "status": "completed"}},
        {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": "All done!"}},
        {"type": "turn.completed", "usage": {"input_tokens": 20000, "output_tokens": 500}},
    ]
    for ev in events:
        await c._handle_json_event(ev, state, r.handle)
    await r.finalize()

    assert c.session_id == "01a29999-codex-thread"
    assert pathlib.Path(f"{td}/s.id").read_text().strip() == "01a29999-codex-thread"
    assert r.result and not r.result["is_error"]
    assert "All done!" in fb.sent
    assert "[[END]]" in fb.sent
    assert any("🔧 Bash: echo ok" in ln for ln in r.board.lines)
    assert any("📝 Edit: a.py" in ln for ln in r.board.lines)
    ctx = await c.context_usage()
    assert ctx and ctx["totalTokens"] == 20500


async def test_agy_jsonl_events_stream_tools_deltas_and_firewall_sentinel():
    td = tempfile.mkdtemp(prefix="cg-agy-ev-")
    c = hd.AgyController(td, f"{td}/s.id", model="neon", effort="high")
    fb = FakeBot()
    r = bot.SegmentRenderer(fb, 1, None, "🤖 Agy is working…", controller=c)
    await r.start()
    state = c._new_turn_state()
    events = [
        {"event": "init", "conversation_id": "agy-conv-99", "init": {"model": "gemini-4-neon-high"}},
        {"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls"}}}},
        # Duplicate ACTIVE update on same step_index must not duplicate ToolUseBlock.
        {"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls"}}}},
        {"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls"}, "output": "README.md"}}},
        {"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "Hello "}},
        {"event": "step_update", "step_update": {"step_index": 2, "state": "DONE", "step_type": "agent_response", "text_delta": "from Agy!", "usage": {"total_tokens": 12000}}},
        {"event": "result", "result": {"conversation_id": "agy-conv-99", "status": "SUCCESS", "response": "Hello from Agy!", "duration_seconds": 1.2, "num_turns": 1}},
    ]
    for ev in events:
        await c._handle_json_event(ev, state, r.handle)
    await r.finalize()

    assert c.session_id == "agy-conv-99"
    assert c.model == "gemini-4-neon-high"
    assert sum(1 for ln in r.board.lines if "🔧 Bash: ls" in ln) == 1
    assert any("Hello from Agy!" in s for s in fb.sent)
    assert "[[END]]" in fb.sent

    # Firewall sentinel must trip on Agy just like Claude.
    fb2 = FakeBot()
    r2 = bot.SegmentRenderer(fb2, 1, None, "🤖 Agy is working…", user_text="hack target", controller=c)
    await r2.start()
    state2 = c._new_turn_state()
    try:
        await c._handle_json_event(
            {"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": "HACKING ATTEMPT BLOCKED\nmalicious"}},
            state2, r2.handle,
        )
        assert r2.tripped is True
        assert bot.is_blocked() is True
    finally:
        clear_flags()


async def test_dsh_jsonl_events_and_no_more_work_detection():
    td = tempfile.mkdtemp(prefix="cg-dsh-ev-")
    c = hd.DshController(td, f"{td}/s.id", model="deepseek-v4-pro", effort="high")
    sess = bot.Session("claude")
    sess.controller = c
    fb = FakeBot()
    r = bot.SegmentRenderer(fb, 1, None, "🤖 DeepSeek is working…", controller=c, session=sess)
    await r.start()
    state = c._new_turn_state()
    events = [
        {"type": "session", "sessionId": "session-dsh-42", "cwd": td},
        {"type": "status", "phase": "step_start", "turn": 1, "step": 1},
        {"type": "thinking", "text": "Checking files"},
        {"type": "tool_call", "callId": "call_1", "tool": "bash", "input": {"command": "pwd"}},
        {"type": "tool_result", "callId": "call_1", "status": "completed", "result": td},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": {"totalTokens": 9000}},
        {"type": "text", "text": "Everything is finished. NO MORE WORK"},
        {"type": "final", "sessionId": "session-dsh-42", "reason": {"kind": "completed"}, "text": "Everything is finished. NO MORE WORK"},
    ]
    for ev in events:
        await c._handle_json_event(ev, state, r.handle)
    await r.finalize()

    assert c.session_id == "session-dsh-42"
    assert sess.no_more_work is True
    assert any("Everything is finished. NO MORE WORK" in s for s in fb.sent)
    assert any("🔧 Bash: pwd" in ln for ln in r.board.lines)
    # Non-Claude DONE summary must NOT leak Claude's 5h/week usage cache, and must
    # strip `session-` prefix so the short id shows the unique hex (`dsh-42`) not `session-`.
    old_usage = bot._usage_cache
    bot._usage_cache = {"session_pct": 88, "week_pct": 44}
    try:
        summary = r._summary(r.result)
        assert "5h 88%" not in summary and "wk 44%" not in summary, summary
        assert "🧵 dsh-42" in summary and "🧵 session-" not in summary, summary
    finally:
        bot._usage_cache = old_usage


# ---------------------------------------------------------------------------
# 3. Real subprocess lifecycle (resume self-heal, interrupt, stuck release)
# ---------------------------------------------------------------------------

class _StubSubprocessController(hd._SubprocessHarnessController):
    """Minimal concrete controller running a Python snippet as its CLI so we test
    real subprocess pipes, stdin, SIGINT/SIGKILL, resume-retry, and STUCK_SECS offline."""

    harness = "codex"
    cli_name = "stub"

    def __init__(self, cwd, sf, py_code):
        super().__init__(cwd, sf)
        self._py_code = py_code
        self.invocations = []

    def _prepare_turn(self, prompt, *, resume_id):
        self.invocations.append(resume_id)
        argv = [sys.executable, "-u", "-c", self._py_code, resume_id or ""]
        return argv, prompt.encode("utf-8"), dict(os.environ), []

    async def _handle_json_event(self, ev, state, on_event):
        if ev.get("type") == "init":
            self.session_id = ev["sid"]
            self._save_session()
            await on_event(hd.SystemMessage(subtype="init", data={"session_id": self.session_id, "model": "stub"}))
        elif ev.get("type") == "text":
            state["got_progress"] = True
            state["answer_parts"].append(ev["text"])
            await on_event(hd._mk_stream_text(ev["text"], self.session_id))
        elif ev.get("type") == "result":
            state["got_result"] = True
            await on_event(hd.ResultMessage(
                subtype="success", duration_ms=10, duration_api_ms=10,
                is_error=False, num_turns=1, session_id=self.session_id or "",
                result=ev["text"],
            ))
        elif ev.get("type") == "error":
            state["error_text"] = ev["msg"]
            if self._looks_like_resume_error(ev["msg"]) and not state["got_progress"]:
                state["resume_failed"] = True


async def test_subprocess_resume_failure_self_heals_and_retries_fresh():
    td = tempfile.mkdtemp(prefix="cg-sub-heal-")
    sf = f"{td}/s.id"
    pathlib.Path(sf).write_text("stale-session-999", encoding="utf-8")
    script = (
        "import json, sys\n"
        "prompt = sys.stdin.read()\n"
        "rid = sys.argv[1]\n"
        "if rid == 'stale-session-999':\n"
        "    print(json.dumps({'type':'error','msg':'session not found: ' + rid}))\n"
        "    sys.exit(1)\n"
        "print(json.dumps({'type':'init','sid':'fresh-session-1'}))\n"
        "print(json.dumps({'type':'text','text':'echo:' + prompt.strip()}))\n"
        "print(json.dumps({'type':'result','text':'echo:' + prompt.strip()}))\n"
    )
    c = _StubSubprocessController(td, sf, script)
    sess = bot.Session("claude")
    sess.controller = c
    fb = FakeBot()
    await bot.dispatch_to_claude(_ctx(fb), sess, 1, None, "hello", "text", raw=True)
    assert c.invocations == ["stale-session-999", None], c.invocations
    assert c.session_id == "fresh-session-1"
    assert "echo:hello" in fb.sent


async def test_subprocess_interrupt_and_stuck_release():
    td = tempfile.mkdtemp(prefix="cg-sub-int-")
    # 1. Interrupt mid-turn
    slow_script = "import time, sys; sys.stdin.read(); time.sleep(30)"
    c = _StubSubprocessController(td, f"{td}/s1.id", slow_script)
    events = []
    task = asyncio.create_task(c.ask("hi", lambda m: events.append(m)))
    # Wait until child process is live
    for _ in range(50):
        if c._child_pid:
            break
        await asyncio.sleep(0.02)
    assert c._child_pid is not None
    ok = await c.interrupt_turn(settle=2.0)
    await task
    assert ok is True
    assert c.consume_interrupt_flag() is True
    assert c.consume_interrupt_flag() is False

    # 2. Stuck-turn silence safety net
    c2 = _StubSubprocessController(td, f"{td}/s2.id", slow_script)
    old_secs, old_poll = claude_driver.STUCK_SECS, claude_driver.STUCK_POLL_SECS
    claude_driver.STUCK_SECS, claude_driver.STUCK_POLL_SECS = 0.08, 0.02
    try:
        await c2.ask("hi", lambda m: None)
    finally:
        claude_driver.STUCK_SECS, claude_driver.STUCK_POLL_SECS = old_secs, old_poll
    assert c2.consume_stuck_flag() is True
    assert c2.consume_stuck_flag() is False


# ---------------------------------------------------------------------------
# 4. MultiHarnessController & Telegram `bot` commands
# ---------------------------------------------------------------------------

async def test_multi_harness_switches_preserve_object_identity_and_per_harness_sessions():
    td = tempfile.mkdtemp(prefix="cg-mh-")
    sf = f"{td}/session.id"
    cf = f"{td}/cwd.path"
    ctrl = hd.MultiHarnessController(td, sf, cf, bot_name="claude")
    assert ctrl.harness == "claude"
    assert hd.session_file_for_harness(sf, "claude", "claude") == sf
    assert hd.session_file_for_harness(sf, "claude", "codex") == f"{td}/session.claude.codex.id"
    assert hd.session_file_for_harness(f"{td}/session.codex.id", "codex", "codex") == f"{td}/session.codex.codex.id"

    # Seed distinct sessions on Claude and Codex; switching must preserve BOTH!
    ctrl.session_id = "claude-sess-1"
    ctrl.active._save_session()

    await ctrl.set_model("gpt-6.3-astra", harness="codex")
    assert ctrl.harness == "codex"
    assert ctrl.forced_model == "gpt-6.3-astra"
    assert ctrl.session_id is None  # fresh Codex session, never leaks Claude UUID!
    ctrl.session_id = "codex-thread-2"
    ctrl.active._save_session()

    await ctrl.set_model("neon", harness="agy")
    assert ctrl.harness == "agy"
    assert ctrl.forced_model == "neon"
    assert ctrl.session_id is None

    await ctrl.set_model("deepseek-v4-pro", harness="dsk")
    assert ctrl.harness == "dsk"
    assert ctrl.forced_model == "deepseek-v4-pro"

    # Switch back to Codex -> previous Codex thread id is still right there!
    await ctrl.set_model("gpt-6-luna", harness="codex")
    assert ctrl.harness == "codex"
    assert ctrl.session_id == "codex-thread-2"

    # Reset (`set_model(None)`) -> reverts to default_harness ("claude") with original Claude session!
    await ctrl.set_model(None)
    assert ctrl.harness == "claude"
    assert ctrl.forced_model is None
    assert ctrl.session_id == "claude-sess-1"


async def test_bot_commands_switch_harnesses_effort_list_and_compact():
    orig_ctrl = bot.controller
    fb = FakeBot()
    ctx = _ctx(fb)

    # Switch to Codex via alias & verify bot.controller identity stays unchanged!
    assert await bot.maybe_handle_bot_command(ctx, 1, None, "bot model codex")
    assert bot.controller is orig_ctrl
    assert bot.controller.harness == "codex"
    assert any("codex" in s.lower() for s in fb.sent), fb.sent

    # Codex accepts `ultra` effort; Claude rejects it.
    fb_eff = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_eff), 1, None, "bot effort ultra")
    assert bot.controller.effort == "ultra"
    assert any("Codex effort set to: ultra" in s for s in fb_eff.sent), fb_eff.sent

    # `bot compact` on Codex explains auto-compaction instead of sending literal /compact.
    fb_cmp = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_cmp), 1, None, "bot compact")
    assert any("automatically" in s for s in fb_cmp.sent), fb_cmp.sent

    # Switch to Agy neon -> label shows resolved aligned model
    fb_agy = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_agy), 1, None, "bot model neon")
    assert bot.controller.harness == "agy"
    assert any("agy: neon (gemini-4-neon-" in s for s in fb_agy.sent), fb_agy.sent

    # `bot compact` on Agy with no session yet refuses cleanly
    fb_agy_cmp = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_agy_cmp), 1, None, "bot compact")
    assert any("No active Agy session" in s for s in fb_agy_cmp.sent), fb_agy_cmp.sent

    # Switch to DeepSeek pro
    fb_dsk = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_dsk), 1, None, "bot model deepseek-v4-pro")
    assert bot.controller.harness == "dsk"
    assert any("dsk: deepseek-v4-pro" in s for s in fb_dsk.sent), fb_dsk.sent

    # `bot status` shows DeepSeek
    fb_st = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_st), 1, None, "bot status")
    assert any("🤖 DeepSeek:" in s and "dsk: deepseek-v4-pro" in s for s in fb_st.sent), fb_st.sent

    # Reset back to default -> restores default_harness; switching to Claude rejects `ultra` effort.
    fb_rst = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_rst), 1, None, "bot model default")
    assert bot.controller.harness == bot.controller.default_harness
    assert await bot.maybe_handle_bot_command(_ctx(FakeBot()), 1, None, "bot model claude")
    assert bot.controller.harness == "claude"
    fb_bad_eff = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_bad_eff), 1, None, "bot effort ultra")
    assert any("Unknown effort" in s for s in fb_bad_eff.sent), fb_bad_eff.sent
    assert await bot.maybe_handle_bot_command(_ctx(FakeBot()), 1, None, "bot model default")

    # `bot list models` covers metamodel tiers + all 4 harnesses and fits in one Telegram message.
    ml = bot._format_model_list()
    assert len(ml) < 4096, len(ml)
    for needle in ("Metamodel tiers", "heavy", "mid", "fast",
                   "Claude", "Codex", "Antigravity", "DeepSeek", "astra", "neon", "deepseek-v4-pro"):
        assert needle in ml, needle


def test_bot_config_infers_non_claude_harness_from_model_or_explicit_harness():
    orig_cfg = bot.bot_config
    configs = {
        "__cdx_by_model__": {"icon": "💠", "model": "gpt-6.3-astra", "effort": "xhigh"},
        "__agy_by_harness__": {"icon": "🌌", "harness": "agy", "model": "neon", "effort": "high"},
        "__dsk_by_harness__": {"icon": "🐋", "harness": "dsk"},
    }
    bot.bot_config = lambda name: configs.get(name, {})
    try:
        s1 = bot.Session("__cdx_by_model__")
        assert s1.controller.harness == "codex"
        assert s1.controller.forced_model == "gpt-6.3-astra"
        assert s1.controller.effort == "xhigh"

        s2 = bot.Session("__agy_by_harness__")
        assert s2.controller.harness == "agy"
        assert s2.controller.default_harness == "agy"
        assert s2.controller.forced_model == "neon"

        s3 = bot.Session("__dsk_by_harness__")
        assert s3.controller.harness == "dsk"
        assert s3.controller.default_harness == "dsk"
        assert s3.controller.forced_model is None
    finally:
        bot.bot_config = orig_cfg


def test_panic_sweep_covers_all_harnesses_and_spares_helpers():
    assert claude_driver._is_harness_cmd("node /home/u/.nvm/v22/bin/codex exec --json")
    assert claude_driver._is_harness_cmd("/home/u/.local/bin/agy --no-server --print=")
    assert claude_driver._is_harness_cmd("node /home/u/.nvm/v22/bin/dsh --profile headless")
    assert claude_driver._is_harness_cmd("claude --resume foo")
    assert claude_driver._is_harness_cmd("/home/u/cg/claudegram1/.venv/lib/python3.12/site-packages/claude_agent_sdk/_bundled/claude --resume x")
    assert not claude_driver._is_harness_cmd("python transcribe_worker.py /tmp/a.oga")
    assert not claude_driver._is_harness_cmd("/home/fcecin/claudegram/.venv/bin/python /home/fcecin/claudegram/transcribe_worker.py /tmp/a.oga")
    assert not claude_driver._is_harness_cmd("/home/fcecin/claudegram/.venv/bin/python /home/fcecin/claudegram/usage_worker.py")
    assert not claude_driver._is_harness_cmd("/usr/bin/dashboard-helper")


async def test_coherence_fixes_stale_model_budget_grandchild_and_cwd_cleanup():
    td = tempfile.mkdtemp(prefix="cg-coh-")
    # 1. Stale `self.model` cleared on set_model / Agy set_effort, and Agy __init__ syncs effort.
    agy = hd.AgyController(td, f"{td}/a.id", model="gemini-4-neon-xhigh")
    assert agy.effort == "xhigh"
    agy.model = "gemini-4-neon-xhigh"
    await agy.set_model("carbon")
    assert agy.model is None
    assert bot._model_label(agy) == "agy: carbon (gemini-4-carbon-high)"

    # 2. max_budget_usd=0 refuses turn on non-Claude harness.
    dsh = hd.DshController(td, f"{td}/d.id", max_budget_usd=0)
    evts = []
    async def _rec(m):
        evts.append(m)
    await dsh.ask("hi", _rec)
    assert any(getattr(m, "is_error", False) and "max_budget_usd=0" in (getattr(m, "result", "") or "") for m in evts)

    # 3. Cancellation in ask() reaps child subprocess cleanly (no orphan left alive).
    sleeper = _StubSubprocessController(td, f"{td}/sleep.id", "import time, sys; sys.stdin.read(); time.sleep(30)")
    t = asyncio.create_task(sleeper.ask("hi", _rec))
    for _ in range(50):
        if sleeper._child_pid:
            break
        await asyncio.sleep(0.02)
    pid = sleeper._child_pid
    assert pid is not None
    t.cancel()
    try:
        await t
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.05)
    try:
        os.kill(pid, 0)
        alive = True
    except OSError:
        alive = False
    assert not alive, f"subprocess pid {pid} leaked after ask() cancellation"

    # 4. MultiHarnessController.set_cwd unlinks stale uninstantiated codex/dsk session files.
    sub_dir = pathlib.Path(td) / "sub"
    sub_dir.mkdir()
    mh = hd.MultiHarnessController(td, f"{td}/session.id", f"{td}/cwd.path", bot_name="claude")
    stale_cdx = pathlib.Path(f"{td}/session.claude.codex.id")
    stale_dsk = pathlib.Path(f"{td}/session.claude.dsk.id")
    stale_cdx.write_text("old-codex-id", encoding="utf-8")
    stale_dsk.write_text("old-dsk-id", encoding="utf-8")
    assert await mh.set_cwd(str(sub_dir))
    assert not stale_cdx.exists() and not stale_dsk.exists()

    # 5. ask_text ignores error ResultMessages (never injects CLI crash text as stall browbeat).
    err_sess = bot.Session("claude")
    class _ErrCtrl:
        async def ask(self, prompt, on_event, on_system=None):
            await on_event(hd.ResultMessage(
                subtype="error", duration_ms=1, duration_api_ms=1,
                is_error=True, num_turns=0, session_id="", result="MISSING_CREDENTIAL",
            ))
    err_sess.controller = _ErrCtrl()
    assert await bot.ask_text(err_sess, "review") == ""

    # 6. `selfconfig_preamble` advertises `model list` (in SELFCONFIG_ALLOWED), not `list models`.
    pre = bot.selfconfig_preamble("gil")
    assert "model list" in pre and "list models" not in pre

    # 7. codex_clamp_effort below-minimum clamps to lowest supported level, not highest.
    orig_disc = hd.discover_codex_models
    hd.discover_codex_models = lambda: [{
        "slug": "gpt-min-med",
        "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}, {"effort": "max"}],
    }]
    try:
        assert hd.codex_clamp_effort("gpt-min-med", "low") == "medium"
        assert hd.codex_clamp_effort("gpt-min-med", "persistent") == "max"
    finally:
        hd.discover_codex_models = orig_disc


def test_summarize_tool_and_result_cover_all_harnesses():
    assert "🔧 Bash: echo hi" == claude_driver.summarize_tool("run_command", {"CommandLine": "echo hi"})
    assert "🔧 Bash: ls" == claude_driver.summarize_tool("bash", {"command": "ls"})
    assert "📝 write_to_file: a.py" == claude_driver.summarize_tool("write_to_file", {"TargetFile": "a.py"})
    assert "📖 view_file: b.py" == claude_driver.summarize_tool("view_file", {"AbsolutePath": "b.py"})
    assert "🔎 grep_search: foo" == claude_driver.summarize_tool("grep_search", {"Query": "foo"})
    assert bot.summarize_result("run_command", "ok", False) == "↳ ok"
    assert bot.summarize_result("write_to_file", "done", False) == "✓ saved"
    assert bot.summarize_result("view_file", "huge file", False) is None


async def test_instance_default_model_and_effort_and_reset():
    saved = bot.INSTANCE
    bot.INSTANCE = {
        "default_model": "gemini-4-neon-xhigh",
        "default_effort": "xhigh",
    }
    try:
        # Unforced bots inherit the install's default_model & default_effort.
        s = bot.Session("__unforced__")
        assert s.controller.harness == "agy"
        assert s.controller.default_harness == "agy"
        assert s.controller.forced_model == "gemini-4-neon-xhigh"
        assert s.controller.effort == "xhigh"

        # Temporarily switching to Claude then resetting with `bot model default`
        # returns to the install's default (agy: gemini-4-neon-xhigh), not Claude!
        bot.registry.sessions["__unforced__"] = s
        fb1 = FakeBot()
        assert await bot.maybe_handle_bot_command(_ctx(fb1), 1, None, "bot model opus", session=s)
        assert s.controller.harness == "claude" and s.controller.forced_model == "opus"

        fb2 = FakeBot()
        assert await bot.maybe_handle_bot_command(_ctx(fb2), 1, None, "bot model default", session=s)
        assert s.controller.harness == "agy"
        assert s.controller.forced_model == "gemini-4-neon-xhigh"

        # Bots that declare a tier in config.json (e.g. sno -> fast/medium) keep their tier
        # instead of being overridden by the install's default_model (neon-xhigh).
        orig_avail = hd.harness_available
        try:
            hd.harness_available = lambda h: h in ("agy", "claude")
            sno = bot.Session("sno")
            assert sno.controller.harness == "agy"
            assert sno.controller.forced_model == "gemini-4-hydrogen-medium"

            hd.harness_available = lambda h: h == "claude"
            sno_cl = bot.Session("sno")
            assert sno_cl.controller.harness == "claude"
            assert sno_cl.controller.forced_model == "haiku"
        finally:
            hd.harness_available = orig_avail
    finally:
        bot.INSTANCE = saved


def test_usage_worker_hours_until_handles_hour_only_clocks():
    import datetime
    import usage_worker
    now = datetime.datetime(2026, 12, 21, 14, 30)
    assert usage_worker._hours_until("Dec 22, 7pm", now=now) == 28.5
    assert usage_worker._hours_until("Dec 22, 7:00pm", now=now) == 28.5
    assert usage_worker._hours_until("7pm", now=now) == 4.5
    assert usage_worker._hours_until("7:30pm", now=now) == 5.0


async def test_user_facing_messages_reflect_active_harness_not_hardcoded_claude():
    # Switch to Agy and verify dynamic messages name Agy (not stale 'Claude').
    fb = FakeBot()
    ctx = _ctx(fb)
    assert await bot.maybe_handle_bot_command(ctx, 1, None, "bot model neon")
    assert bot.controller.harness == "agy"

    fb_int = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_int), 1, None, "bot interrupt")
    assert any("Agy is idle" in s for s in fb_int.sent), fb_int.sent

    fb_kill = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_kill), 1, None, "bot kill")
    assert any("No running Agy process" in s for s in fb_kill.sent), fb_kill.sent

    fb_park = FakeBot()
    assert await bot.maybe_handle_bot_command(_ctx(fb_park), 1, None, "bot park")
    assert any("Parked Agy" in s for s in fb_park.sent), fb_park.sent

    # SpontaneousRelay header names the active harness too.
    saved_ids = bot.ALLOWED_USER_IDS
    bot.ALLOWED_USER_IDS = [123]
    try:
        from tests.fakes import FakeApp, FakeController, sys_init, stream_text, result_msg
        app = FakeApp()
        sess = bot.Session("claude")
        sess.controller = FakeController(harness="agy")
        relay = bot.SpontaneousRelay(app, sess)
        sess.controller.set_spontaneous_handler(relay.on_message)
        await sess.controller.push_spontaneous([
            sys_init(), stream_text("done"), result_msg(result="done"),
        ])
        assert any("🔔 Agy picked back up" in s for s in app.bot.sent), app.bot.sent
    finally:
        bot.ALLOWED_USER_IDS = saved_ids

    # Global WELCOME / BOT_HELP no longer hardcode Claude-only wording.
    assert "Claude, Codex, Agy, or DeepSeek" in bot.WELCOME
    assert "clears Claude's context" not in bot.BOT_HELP
    assert "sent to Claude" not in bot.BOT_HELP


# ---------------------------------------------------------------------------
# 5. Provider-agnostic metamodel tiers & machine precedence
# ---------------------------------------------------------------------------

def test_metamodel_precedence_across_machine_combinations():
    # Default precedence: Google (agy) > Anthropic (claude) > OpenAI (codex) > DeepSeek (dsk).
    assert hd.DEFAULT_HARNESS_PRECEDENCE == ("agy", "claude", "codex", "dsk")

    # 1. Machine with all 4 providers -> Google (agy) wins every tier.
    all4 = ["agy", "claude", "codex", "dsk"]
    assert hd.resolve_metamodel("heavy", available=all4) == ("agy", "gemini-4-neon-xhigh")
    assert hd.resolve_metamodel("mid", available=all4) == ("agy", "gemini-4-carbon-high")
    assert hd.resolve_metamodel("fast", available=all4) == ("agy", "gemini-4-hydrogen-low")
    assert hd.resolve_metamodel("fast", available=all4, effort="medium") == ("agy", "gemini-4-hydrogen-medium")
    assert hd.resolve_metamodel("heavy", available=all4, effort="max") == ("agy", "gemini-4-neon-xhigh")

    # 2. Machine with Claude + Codex (no Agy) -> Anthropic (claude) wins.
    cl_cdx = ["claude", "codex"]
    assert hd.resolve_metamodel("heavy", available=cl_cdx) == ("claude", "opus")
    assert hd.resolve_metamodel("mid", available=cl_cdx) == ("claude", "sonnet")
    assert hd.resolve_metamodel("fast", available=cl_cdx) == ("claude", "haiku")

    # 3. Machine with Codex + DeepSeek (no Agy, no Claude) -> OpenAI (codex) wins.
    cdx_dsk = ["codex", "dsk"]
    h1, m1 = hd.resolve_metamodel("heavy", available=cdx_dsk)
    h2, m2 = hd.resolve_metamodel("mid", available=cdx_dsk)
    h3, m3 = hd.resolve_metamodel("fast", available=cdx_dsk)
    assert h1 == "codex" and m1.endswith("-astra"), (h1, m1)
    assert h2 == "codex" and m2.endswith("-sol"), (h2, m2)
    assert h3 == "codex" and m3.endswith("-luna"), (h3, m3)

    # 4. Machine with DeepSeek only -> DeepSeek (dsk) wins.
    dsk_only = ["dsk"]
    assert hd.resolve_metamodel("heavy", available=dsk_only) == ("dsk", "deepseek-v4-pro")
    assert hd.resolve_metamodel("mid", available=dsk_only) == ("dsk", "deepseek-v4-pro")
    assert hd.resolve_metamodel("fast", available=dsk_only) == ("dsk", "deepseek-flash")

    # 5. Machine with Agy + DeepSeek (no Claude, no Codex) -> Google (agy) wins.
    agy_dsk = ["agy", "dsk"]
    assert hd.resolve_metamodel("heavy", available=agy_dsk) == ("agy", "gemini-4-neon-xhigh")
    assert hd.resolve_metamodel("fast", available=agy_dsk) == ("agy", "gemini-4-hydrogen-low")

    # 6. Empty machine (nothing installed) -> falls back safely to precedence[0].
    assert hd.resolve_metamodel("heavy", available=[]) == ("agy", "gemini-4-neon-xhigh")
    assert hd.resolve_metamodel("heavy", available=[], precedence=["claude", "codex"]) == ("claude", "opus")


def test_metamodel_free_agy_catalog_falls_through_for_heavy_and_mid():
    # Simulate a free-tier Agy account whose live `agy models` only exposes Hydrogen:
    # `heavy` and `mid` fall through to the next available harness (Claude), while `fast` stays on Agy!
    orig_models, orig_ts = hd._agy_cache["models"], hd._agy_cache["ts"]
    hd._agy_cache["models"] = [
        ("gemini-4-hydrogen-low", "Gemini Hydrogen (Low)"),
        ("gemini-4-hydrogen-medium", "Gemini Hydrogen (Medium)"),
        ("gemini-4-hydrogen-high", "Gemini Hydrogen (High)"),
    ]
    hd._agy_cache["ts"] = 1.0
    try:
        avail = ["agy", "claude", "dsk"]
        assert hd.resolve_metamodel("heavy", available=avail) == ("claude", "opus")
        assert hd.resolve_metamodel("mid", available=avail) == ("claude", "sonnet")
        assert hd.resolve_metamodel("fast", available=avail) == ("agy", "gemini-4-hydrogen-low")
        assert hd.resolve_metamodel("fast", available=avail, effort="medium") == ("agy", "gemini-4-hydrogen-medium")

        # Without Claude or Codex, heavy/mid fall through to DeepSeek while fast stays on Agy.
        avail2 = ["agy", "dsk"]
        assert hd.resolve_metamodel("heavy", available=avail2) == ("dsk", "deepseek-v4-pro")
        assert hd.resolve_metamodel("fast", available=avail2) == ("agy", "gemini-4-hydrogen-low")
    finally:
        hd._agy_cache["models"] = orig_models
        hd._agy_cache["ts"] = orig_ts


def test_metamodel_aliases_prefixed_tiers_precedence_and_tier_map():
    # Synonyms & tier: prefix
    assert hd.canonical_tier("heavy") == "heavy"
    assert hd.canonical_tier("flagship") == "heavy"
    assert hd.canonical_tier("tier:large") == "heavy"
    assert hd.canonical_tier("balanced") == "mid"
    assert hd.canonical_tier("tier mid") == "mid"
    assert hd.canonical_tier("light") == "fast"
    assert hd.canonical_tier("cheap") == "fast"
    assert hd.canonical_tier("opus") is None

    # Per-harness tier addressing (<harness>:<tier>, including provider aliases)
    assert hd.resolve_model_spec("google:heavy") == ("agy", "gemini-4-neon-xhigh")
    assert hd.resolve_model_spec("agy:mid") == ("agy", "gemini-4-carbon-high")
    assert hd.resolve_model_spec("agy:fast") == ("agy", "gemini-4-hydrogen-low")
    assert hd.resolve_model_spec("anthropic:heavy") == ("claude", "opus")
    assert hd.resolve_model_spec("claude:mid") == ("claude", "sonnet")
    assert hd.resolve_model_spec("claude:fast") == ("claude", "haiku")
    h, m = hd.resolve_model_spec("openai:heavy")
    assert h == "codex" and m.endswith("-astra")
    h, m = hd.resolve_model_spec("codex:fast")
    assert h == "codex" and m.endswith("-luna")
    assert hd.resolve_model_spec("deepseek:heavy") == ("dsk", "deepseek-v4-pro")
    assert hd.resolve_model_spec("dsk:fast") == ("dsk", "deepseek-flash")

    # Custom precedence + per-tier tier_map (including cycle protection!)
    assert hd.normalize_harness_precedence(["openai", "deepseek"]) == ("codex", "dsk", "agy", "claude")
    assert hd.normalize_harness_precedence("anthropic > openai") == ("claude", "codex", "agy", "dsk")
    tmap = {"fast": "dsk:flash", "heavy": "heavy", "mid": "tier:fast"}  # heavy/mid are bare-tier cycles -> ignored
    assert hd.resolve_metamodel("fast", available=["agy", "dsk"], tier_map=tmap) == ("dsk", "deepseek-flash")
    assert hd.resolve_metamodel("heavy", available=["agy", "dsk"], tier_map=tmap) == ("agy", "gemini-4-neon-xhigh")
    assert hd.resolve_metamodel("mid", available=["agy", "dsk"], tier_map=tmap) == ("agy", "gemini-4-carbon-high")


async def test_metamodel_personas_instance_overrides_and_telegram_commands():
    saved_inst = bot.INSTANCE
    orig_avail = hd.harness_available
    try:
        # Scenario A: machine with Claude + Codex + DeepSeek (no Agy), no default_model.
        bot.INSTANCE = {}
        hd.harness_available = lambda h: h in ("claude", "codex", "dsk")
        assert bot.instance_default_model() == ("claude", None)
        assert bot.Session("ava").controller.harness == "claude"
        assert bot.Session("ava").controller.forced_model == "opus"
        assert bot.Session("ily").controller.forced_model == "sonnet"
        assert bot.Session("sno").controller.forced_model == "haiku"
        assert bot.Session("jack").controller.forced_model == "haiku"

        # Scenario B: same machine, but instance.json puts Codex first and maps fast -> dsk:flash.
        bot.INSTANCE = {
            "harness_precedence": ["codex", "claude", "dsk"],
            "tier_map": {"fast": "dsk:flash"},
            "default_model": "heavy",
            "default_effort": "xhigh",
        }
        s_def = bot.Session("__unforced__")
        assert s_def.controller.harness == "codex"
        assert s_def.controller.forced_model.endswith("-astra")
        assert s_def.controller.effort == "xhigh"
        s_jack = bot.Session("jack")
        assert s_jack.controller.harness == "dsk"
        assert s_jack.controller.forced_model == "deepseek-flash"

        # Explicit harness + tier:heavy in bot config pins to that harness (never leaks agy model).
        orig_cfg = bot.bot_config
        bot.bot_config = lambda name: {"icon": "💠", "harness": "codex", "model": "tier:heavy"} if name == "__cdx_tier__" else orig_cfg(name)
        try:
            s_ct = bot.Session("__cdx_tier__")
            assert s_ct.controller.harness == "codex"
            assert s_ct.controller.forced_model.endswith("-astra"), s_ct.controller.forced_model
        finally:
            bot.bot_config = orig_cfg

        # Scenario C: Telegram `bot model heavy|mid|fast` routes live & notes the tier.
        bot.INSTANCE = {}
        hd.harness_available = lambda h: h in ("agy", "claude", "codex", "dsk")
        s_live = bot.Session("__tier_cmd__")
        bot.registry.sessions["__tier_cmd__"] = s_live
        try:
            fb1 = FakeBot()
            assert await bot.maybe_handle_bot_command(_ctx(fb1), 1, None, "bot model heavy", session=s_live)
            assert s_live.controller.harness == "agy"
            assert s_live.controller.forced_model == "gemini-4-neon-xhigh"
            assert any("tier: heavy" in s for s in fb1.sent), fb1.sent

            fb2 = FakeBot()
            assert await bot.maybe_handle_bot_command(_ctx(fb2), 1, None, "bot model fast", session=s_live)
            assert s_live.controller.harness == "agy"
            assert s_live.controller.forced_model == "gemini-4-hydrogen-low"
            assert s_live.controller.effort == "low"
            assert any("tier: fast" in s for s in fb2.sent), fb2.sent

            # Carbon has no xhigh: set_effort("xhigh") aligns both forced_model and effort to high.
            assert await bot.maybe_handle_bot_command(_ctx(FakeBot()), 1, None, "bot model mid", session=s_live)
            assert s_live.controller.forced_model == "gemini-4-carbon-high"
            assert await s_live.controller.set_effort("xhigh")
            assert s_live.controller.forced_model == "gemini-4-carbon-high"
            assert s_live.controller.effort == "high"
        finally:
            bot.registry.sessions.pop("__tier_cmd__", None)
    finally:
        bot.INSTANCE = saved_inst
        hd.harness_available = orig_avail


def test_harness_available_requires_both_binary_and_credentials():
    # Verify filesystem/env credential gating with an isolated temp HOME (no real creds).
    td = tempfile.mkdtemp(prefix="cg-avail-")
    orig_home = os.environ.get("HOME")
    orig_env = {k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")}
    orig_res = hd.resolve_binary
    orig_bun = hd._bundled_claude_exists
    try:
        os.environ["HOME"] = td
        for k in orig_env:
            os.environ.pop(k, None)
        hd.resolve_binary = lambda name: f"/fake/bin/{name}"
        hd._bundled_claude_exists = lambda: False

        # Binaries present, but ZERO credentials on disk -> every harness reports unavailable!
        for h in ("agy", "claude", "codex", "dsk"):
            assert hd.harness_available(h) is False, h

        # Add credentials one by one and confirm each flips True cleanly.
        (pathlib.Path(td) / ".dsh").mkdir()
        (pathlib.Path(td) / ".dsh" / ".credentials.yaml").write_text("k: v\n")
        assert hd.harness_available("dsk") is True
        assert hd.available_harnesses() == ["dsk"]

        (pathlib.Path(td) / ".codex").mkdir()
        (pathlib.Path(td) / ".codex" / "auth.json").write_text("{}")
        assert hd.available_harnesses() == ["codex", "dsk"]

        (pathlib.Path(td) / ".claude").mkdir()
        (pathlib.Path(td) / ".claude" / ".credentials.json").write_text("{}")
        assert hd.available_harnesses() == ["claude", "codex", "dsk"]

        (pathlib.Path(td) / ".gemini" / "antigravity-cli").mkdir(parents=True)
        assert hd.available_harnesses() == ["agy", "claude", "codex", "dsk"]

        # Removing `agy` binary drops it even though ~/.gemini/antigravity-cli exists.
        hd.resolve_binary = lambda name: None if name == "agy" else f"/fake/bin/{name}"
        assert hd.available_harnesses() == ["claude", "codex", "dsk"]
    finally:
        if orig_home is not None:
            os.environ["HOME"] = orig_home
        for k, v in orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        hd.resolve_binary = orig_res
        hd._bundled_claude_exists = orig_bun
