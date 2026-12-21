import types

import bot
from tests.fakes import FakeBot, make_fake_session


def test_config_resolution():
    sno = bot.bot_config("sno")
    assert sno["model"] == "fast" and sno["transcribe"] == "fast" and sno["effort"] == "medium"
    assert bot.bot_config("ily")["model"] == "mid" and bot.bot_config("ily")["effort"] == "high"
    assert bot.bot_config("ava")["model"] == "heavy" and bot.bot_config("ava")["effort"] == "max"
    nyx = bot.bot_config("nyx")
    assert nyx["model"] == "heavy" and nyx["effort"] == "max" and nyx["voiceback"] is False
    assert bot.bot_config("blu")["effort"] == "xhigh"
    mx = bot.bot_config("max")
    assert mx["model"] == "heavy" and mx["effort"] == "max" and mx["voice"] == {"name": "bm_fable"}
    assert bot.bot_config("gil")["transcribe"] == "good"
    # Every bot now carries its own icon in config (roster + badges are config-driven).
    for name in ("claude", "blu", "gil", "ava", "ily", "max", "gol", "nyx", "sno"):
        assert bot.bot_config(name).get("icon"), name


def test_forced_model_is_per_session():
    import harness_drivers as hd
    orig_avail = hd.harness_available
    # Verify per-session metamodel tier resolution under both Agy (Google #1) and Claude (#2).
    try:
        hd.harness_available = lambda h: h in ("agy", "claude", "codex", "dsk")
        for name, expected in (
            ("sno", ("agy", "gemini-4-hydrogen-medium")),
            ("ily", ("agy", "gemini-4-carbon-high")),
            ("ava", ("agy", "gemini-4-neon-xhigh")),
            ("nyx", ("agy", "gemini-4-neon-xhigh")),
            ("max", ("agy", "gemini-4-neon-xhigh")),
        ):
            s = bot.Session(name)
            assert (s.controller.harness, s.controller.forced_model) == expected, (name, s.controller.harness, s.controller.forced_model)

        hd.harness_available = lambda h: h in ("claude", "codex")
        for name, expected in (
            ("sno", ("claude", "haiku")),
            ("ily", ("claude", "sonnet")),
            ("ava", ("claude", "opus")),
            ("nyx", ("claude", "opus")),
            ("max", ("claude", "opus")),
        ):
            s = bot.Session(name)
            assert (s.controller.harness, s.controller.forced_model) == expected, (name, s.controller.harness, s.controller.forced_model)
    finally:
        hd.harness_available = orig_avail

    # A bot with no config inherits the code defaults: no forced model, no budget.
    naked = bot.Session("__noconfig__")
    assert naked.controller.forced_model is None
    assert naked.controller.max_budget_usd is None


def test_forced_effort_from_config():
    import harness_drivers as hd
    orig_avail = hd.harness_available
    try:
        # On Agy, `max` aligns to Gemini 4 Neon's top effort (`xhigh`).
        hd.harness_available = lambda h: h == "agy"
        for name, effort in (("ava", "xhigh"), ("ily", "high"), ("sno", "medium"), ("blu", "xhigh")):
            assert bot.Session(name).controller.effort == effort, (name, bot.Session(name).controller.effort)
        # On Claude, `max` stays `max`.
        hd.harness_available = lambda h: h == "claude"
        for name, effort in (("ava", "max"), ("ily", "high"), ("sno", "medium"), ("blu", "xhigh")):
            assert bot.Session(name).controller.effort == effort, (name, bot.Session(name).controller.effort)
    finally:
        hd.harness_available = orig_avail
    assert bot.Session("claude").controller.effort  # a concrete default


def test_model_bots_are_naked_without_main_md():
    for name in ("sno", "ily"):
        assert bot.bot_home(name) is None
        assert "main.md" not in bot.build_prompt("hi", "text", bot_name=name)
    # ava now carries a main.md (the writer/operator persona), so it is NOT naked.
    assert bot.bot_home("ava") is not None


def test_canonical_bot_from_default_bot_config():
    # default_bot now comes from instance.json (bot.INSTANCE), never the environment.
    saved = bot.INSTANCE
    try:
        bot.INSTANCE = {}
        assert bot.canonical_bot() == "claude"            # unset -> fallback
        bot.INSTANCE = {"default_bot": "ava"}
        assert bot.canonical_bot() == "ava"               # a real bot -> canonical
        bot.INSTANCE = {"default_bot": "nope_not_a_bot"}
        assert bot.canonical_bot() == "claude"            # dangling name -> fallback
        bot.INSTANCE = {"default_bot": "claude"}
        assert bot.canonical_bot() == "claude"            # explicit default -> claude
    finally:
        bot.INSTANCE = saved


def test_max_bot():
    import harness_drivers as hd
    home = bot.bot_home("max")
    assert home is not None
    assert (home / "main.md").read_text().strip() == "Read var/main.md if available."
    assert bot.bot_config("max")["model"] == "heavy"
    assert bot.bot_config("max")["effort"] == "max"
    assert bot.bot_config("max").get("protect_settings") is None
    orig_avail = hd.harness_available
    try:
        hd.harness_available = lambda h: h == "agy"
        s_agy = bot.Session("max")
        assert s_agy.controller.harness == "agy" and s_agy.controller.forced_model == "gemini-4-neon-xhigh"
        hd.harness_available = lambda h: h == "claude"
        s_cl = bot.Session("max")
        assert s_cl.controller.harness == "claude" and s_cl.controller.forced_model == "opus"
    finally:
        hd.harness_available = orig_avail


def test_gil_stub():
    home = bot.bot_home("gil")
    assert home is not None
    assert (home / "main.md").read_text().strip() == "Read var/main.md if available."
    assert bot.Session("gil").controller.forced_model is None


async def test_empty_reply_mechanism():
    fb = FakeBot()
    sess = make_fake_session("claude")
    sess.empty_reply = "(nothing here)"
    sess.controller.raises = RuntimeError("model unavailable")
    await bot.dispatch_to_claude(types.SimpleNamespace(bot=fb), sess, 1, None, "hi", "text")
    shown = fb.sent + fb.edited
    assert any("nothing here" in s for s in shown), shown
