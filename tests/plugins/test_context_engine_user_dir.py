"""``context.engine: <name>`` names the active engine, so an engine dropped into
``$HERMES_HOME/plugins/<name>/`` loads without a ``plugins.enabled`` entry and never trips the
"Context engine 'X' not found — falling back to built-in compressor" warning (#61839)."""

import logging
from pathlib import Path
from textwrap import dedent

_ENGINE_SRC = dedent('''
    from agent.context_engine import ContextEngine

    class Demo(ContextEngine):
        @property
        def name(self):
            return "ctx_demo"
        def update_from_response(self, usage):
            pass
        def should_compress(self, prompt_tokens=None):
            return False
        def compress(self, messages, current_tokens=None):
            return messages

    def register(ctx):
        ctx.register_context_engine(Demo())
''')


def test_user_installed_engine_is_selected_by_name(tmp_path: Path, monkeypatch, caplog):
    engine_dir = tmp_path / "plugins" / "ctx_demo"
    engine_dir.mkdir(parents=True)
    (engine_dir / "__init__.py").write_text(_ENGINE_SRC)
    (tmp_path / "plugins" / "notes").mkdir()  # unrelated user plugin: never treated as an engine
    (tmp_path / "plugins" / "notes" / "__init__.py").write_text("def register(ctx): pass\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    from agent.agent_init import _select_context_engine
    from plugins.context_engine import discover_context_engines, load_context_engine

    assert load_context_engine("notes") is None
    assert "ctx_demo" in {name for name, _, _ in discover_context_engines()}
    with caplog.at_level(logging.WARNING, logger="run_agent"):
        engine = _select_context_engine({"context": {"engine": "ctx_demo"}})
        second = _select_context_engine({"context": {"engine": "ctx_demo"}})
    assert engine is not None and engine.name == "ctx_demo"
    assert second is not None and second is not engine
    assert "not found" not in caplog.text


def test_dual_write_enabled_plugin_clones_registered_singleton(tmp_path: Path, monkeypatch):
    src = dedent('''
        from agent.context_engine import ContextEngine

        REGISTRATIONS = 0

        class SharedDemo(ContextEngine):
            def __init__(self):
                self.shared_pool = {"ok": True}
            @property
            def name(self):
                return "dual_demo"
            def __deepcopy__(self, memo):
                clone = SharedDemo.__new__(SharedDemo)
                clone.shared_pool = self.shared_pool
                return clone
            def update_from_response(self, usage):
                pass
            def should_compress(self, prompt_tokens=None):
                return False
            def compress(self, messages, current_tokens=None):
                return messages

        def register(ctx):
            global REGISTRATIONS
            REGISTRATIONS += 1
            ctx.register_context_engine(SharedDemo())
            if hasattr(ctx, "register_command"):
                ctx.register_command("dual-status", lambda args="", **kw: "ok", "status")
    ''')
    engine_dir = tmp_path / "plugins" / "dual_demo"
    engine_dir.mkdir(parents=True)
    (engine_dir / "__init__.py").write_text(src, encoding="utf-8")
    (engine_dir / "plugin.yaml").write_text("name: dual_demo\nversion: 0.1.0\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(
        "context:\n  engine: dual_demo\nplugins:\n  enabled:\n    - dual_demo\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    from agent.agent_init import _select_context_engine
    from hermes_cli import plugins as plugins_mod

    plugins_mod.reset_plugins_for_test() if hasattr(plugins_mod, "reset_plugins_for_test") else setattr(plugins_mod, "_plugin_manager", None)
    try:
        plugins_mod.discover_plugins(force=True)
        template = plugins_mod.get_plugin_context_engine()
        assert template is not None and template.name == "dual_demo"
        a1 = _select_context_engine({"context": {"engine": "dual_demo"}})
        a2 = _select_context_engine({"context": {"engine": "dual_demo"}})
        assert a1 is not template and a2 is not a1
        assert a1.shared_pool is template.shared_pool is a2.shared_pool
        assert "dual-status" in plugins_mod.get_plugin_commands()
    finally:
        setattr(plugins_mod, "_plugin_manager", None)
