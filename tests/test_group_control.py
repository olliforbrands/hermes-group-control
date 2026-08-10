"""Tests for the user-installed group-control plugin at ~/.hermes/plugins/group-control/."""

from __future__ import annotations

import dataclasses
import importlib.util
import shutil
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

from gateway.config import Platform
from gateway.platforms.base import MessageEvent, MessageType
from gateway.session import SessionSource

PLUGIN_SRC = Path.home() / ".hermes" / "plugins" / "group-control"
GROUP_JID = "120363000000000000@g.us"
BOT_JID = "15551234567@s.whatsapp.net"


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    plugin_dest = home / "plugins" / "group-control"
    shutil.copytree(PLUGIN_SRC, plugin_dest)
    (home / "config.yaml").write_text(
        f"""
group_control:
  db_path: {home / "group-control" / "data.db"}
  media_dir: {home / "group-control" / "media"}
  media_max_mb: 50
  default_mode: observe
  admins:
    - "15551234567"
plugins:
  enabled:
    - group-control
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _load_plugin_package():
    if "hermes_plugins" not in sys.modules:
        ns = types.ModuleType("hermes_plugins")
        ns.__path__ = []
        sys.modules["hermes_plugins"] = ns

    plugin_dir = PLUGIN_SRC
    spec = importlib.util.spec_from_file_location(
        "hermes_plugins.group_control_plugin",
        plugin_dir / "__init__.py",
        submodule_search_locations=[str(plugin_dir)],
    )
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "hermes_plugins.group_control_plugin"
    mod.__path__ = [str(plugin_dir)]
    sys.modules["hermes_plugins.group_control_plugin"] = mod
    spec.loader.exec_module(mod)
    return mod


def _group_event(
    text: str = "hello",
    message_id: str = "msg-1",
    raw_message: dict | None = None,
    chat_id: str = GROUP_JID,
    chat_type: str = "group",
) -> MessageEvent:
    return MessageEvent(
        text=text,
        message_id=message_id,
        message_type=MessageType.TEXT,
        raw_message=raw_message or {},
        source=SessionSource(
            platform=Platform.WHATSAPP,
            user_id="6281234567890@s.whatsapp.net",
            chat_id=chat_id,
            user_name="alice",
            chat_name="Test Chat",
            chat_type=chat_type,
        ),
    )


def _reset_ingest_singleton():
    import group_control.state as state_mod

    state_mod.reset_state()


@pytest.fixture(autouse=True)
def _ensure_plugin_on_path():
    _reset_ingest_singleton()
    plugin_dir = str(PLUGIN_SRC)
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    yield
    _reset_ingest_singleton()


class TestPolicy:
    def test_observe_never_replies(self):
        policy = importlib.import_module("group_control.policy")
        event = _group_event(
            raw_message={
                "botIds": [BOT_JID],
                "mentionedIds": [BOT_JID],
            }
        )
        assert policy.should_reply("observe", event) is False

    def test_mention_not_tagged_stays_quiet(self):
        policy = importlib.import_module("group_control.policy")
        event = _group_event(raw_message={"botIds": [BOT_JID], "mentionedIds": []})
        assert policy.should_reply("mention", event) is False

    def test_mention_tagged_replies(self):
        policy = importlib.import_module("group_control.policy")
        event = _group_event(
            raw_message={
                "botIds": [BOT_JID],
                "mentionedIds": [BOT_JID],
            }
        )
        assert policy.should_reply("mention", event) is True


class TestMention:
    def test_slash_prefix_counts_as_mention(self):
        mention = importlib.import_module("group_control.mention")
        event = _group_event(text="/gc mode observe", raw_message={})
        assert mention.is_bot_mentioned(event) is True


class TestStorageAndIngest:
    def test_ingest_idempotent(self, hermes_home):
        _reset_ingest_singleton()
        ingest = importlib.import_module("group_control.ingest")
        event = _group_event(message_id="dup-1")
        mode1, type1, ok1 = ingest.ingest_message(event)
        mode2, type2, ok2 = ingest.ingest_message(event)
        assert ok1 and ok2
        assert mode1 == mode2 == "observe"
        assert type1 == type2 == "group"

        state = importlib.import_module("group_control.state")
        _, store = state.get_state()
        count = store._conn.execute(
            "SELECT COUNT(*) FROM messages WHERE message_id = ?",
            ("dup-1",),
        ).fetchone()[0]
        assert count == 1

    def test_set_chat_mode(self, hermes_home):
        _reset_ingest_singleton()
        storage_mod = importlib.import_module("group_control.storage")
        cfg_mod = importlib.import_module("group_control.config")
        cfg = cfg_mod.load_config()
        store = storage_mod.Storage(cfg.db_path)
        now = "2026-06-02T00:00:00+00:00"
        store.upsert_chat(GROUP_JID, "G", "group", "observe", now)
        assert store.set_chat_mode(GROUP_JID, "mention", now)
        row = store._conn.execute(
            "SELECT mode FROM groups WHERE jid = ?",
            (GROUP_JID,),
        ).fetchone()
        assert row["mode"] == "mention"


class TestMedia:
    def test_media_copy(self, hermes_home, tmp_path):
        media_mod = importlib.import_module("group_control.media")
        src = tmp_path / "photo.jpg"
        src.write_bytes(b"jpeg-bytes")
        media_dir = hermes_home / "group-control" / "media"
        path, mime, size = media_mod.copy_media_files(
            [str(src)],
            ["image/jpeg"],
            media_dir,
            GROUP_JID,
            "m-media",
            max_bytes=1024 * 1024,
        )
        assert path is not None
        assert Path(path).is_file()
        assert mime == "image/jpeg"
        assert size == len(b"jpeg-bytes")

    def test_media_over_size_skipped(self, hermes_home, tmp_path):
        media_mod = importlib.import_module("group_control.media")
        src = tmp_path / "big.bin"
        src.write_bytes(b"x" * 200)
        media_dir = hermes_home / "group-control" / "media"
        path, _, _ = media_mod.copy_media_files(
            [str(src)],
            [],
            media_dir,
            GROUP_JID,
            "m-big",
            max_bytes=50,
        )
        assert path is None


class TestGcCommand:
    def test_mode_mention_updates_db(self, hermes_home):
        _reset_ingest_singleton()
        commands = importlib.import_module("group_control.commands")
        storage_mod = importlib.import_module("group_control.storage")
        cfg_mod = importlib.import_module("group_control.config")
        cfg = cfg_mod.load_config()
        store = storage_mod.Storage(cfg.db_path)
        now = "2026-06-02T12:00:00+00:00"
        store.upsert_chat(GROUP_JID, "G", "group", "observe", now)

        reply = commands.handle_gc_command_for_source(
            "mode mention",
            user_id="15551234567@s.whatsapp.net",
            chat_id=GROUP_JID,
            platform="whatsapp",
        )
        assert "mention" in reply.lower()
        assert store.get_chat_mode(GROUP_JID) == "mention"

    def test_idempotent_observe(self, hermes_home):
        _reset_ingest_singleton()
        commands = importlib.import_module("group_control.commands")
        storage_mod = importlib.import_module("group_control.storage")
        cfg_mod = importlib.import_module("group_control.config")
        cfg = cfg_mod.load_config()
        store = storage_mod.Storage(cfg.db_path)
        now = "2026-06-02T12:00:00+00:00"
        store.upsert_chat(GROUP_JID, "G", "group", "observe", now)

        reply = commands.handle_gc_command_for_source(
            "mode observe",
            user_id="15551234567@s.whatsapp.net",
            chat_id=GROUP_JID,
            platform="whatsapp",
        )
        assert "Already" in reply
        assert store.get_chat_mode(GROUP_JID) == "observe"

    def test_non_admin_ignored(self, hermes_home):
        commands = importlib.import_module("group_control.commands")
        reply = commands.handle_gc_command_for_source(
            "mode mention",
            user_id="9999999999@s.whatsapp.net",
            chat_id=GROUP_JID,
            platform="whatsapp",
        )
        assert reply is None

    def test_empty_admin_list_ignores_everyone(self, hermes_home, monkeypatch):
        commands = importlib.import_module("group_control.commands")
        cfg_mod = importlib.import_module("group_control.config")
        base = cfg_mod.load_config()
        monkeypatch.setattr(
            commands,
            "load_config",
            lambda: dataclasses.replace(base, admins=set()),
        )
        assert (
            commands.handle_gc_command_for_source(
                "mode mention",
                user_id="15551234567@s.whatsapp.net",
                chat_id=GROUP_JID,
                platform="whatsapp",
            )
            is None
        )

    def test_lid_admin_resolves_via_session_mapping(self, tmp_path):
        commands = importlib.import_module("group_control.commands")
        session_dir = tmp_path / "wa-session"
        session_dir.mkdir()
        (session_dir / "lid-mapping-918870764795.json").write_text(
            '"187385665040456"', encoding="utf-8"
        )
        (session_dir / "lid-mapping-187385665040456_reverse.json").write_text(
            '"918870764795"', encoding="utf-8"
        )
        ids = importlib.import_module("group_control.whatsapp_ids")
        with patch.object(ids, "_default_session_dir", return_value=session_dir):
            assert commands.is_admin("187385665040456@lid", {"918870764795"})
            assert not commands.is_admin("187385665040456@lid", {"9999999999"})

    def test_dm_accepted(self, hermes_home):
        _reset_ingest_singleton()
        commands = importlib.import_module("group_control.commands")
        storage_mod = importlib.import_module("group_control.storage")
        cfg_mod = importlib.import_module("group_control.config")
        store = storage_mod.Storage(cfg_mod.load_config().db_path)
        dm_jid = "919999900000@s.whatsapp.net"
        store.upsert_chat(dm_jid, "Customer", "dm", "support", "2026-06-02T12:00:00+00:00")

        reply = commands.handle_gc_command_for_source(
            "mode observe",
            user_id="15551234567@s.whatsapp.net",
            chat_id=dm_jid,
            platform="whatsapp",
        )
        assert "observe" in reply.lower()
        assert store.get_chat_mode(dm_jid) == "observe"


class TestGcHook:
    def test_gc_in_observe_schedules_reply_and_skips(self, hermes_home):
        _reset_ingest_singleton()
        hook = importlib.import_module("group_control.hook")
        commands = importlib.import_module("group_control.commands")
        storage_mod = importlib.import_module("group_control.storage")
        cfg_mod = importlib.import_module("group_control.config")
        cfg = cfg_mod.load_config()
        store = storage_mod.Storage(cfg.db_path)
        now = "2026-06-02T12:00:00+00:00"
        store.upsert_chat(GROUP_JID, "G", "group", "observe", now)

        event = _group_event(
            text="/gc mode mention",
            message_id="gc-hook-1",
        )
        event.source.user_id = "15551234567@s.whatsapp.net"
        gateway = type("GW", (), {"adapters": {Platform.WHATSAPP: object()}})()

        with patch.object(hook, "schedule_reply") as mock_send:
            with patch.object(hook, "ingest_message", return_value=("observe", "group", True)):
                result = hook.on_pre_gateway_dispatch(event, gateway=gateway)

        assert result == {"action": "skip", "reason": "group-control-gc-command"}
        mock_send.assert_called_once()
        assert store.get_chat_mode(GROUP_JID) == "mention"
        reply_text = mock_send.call_args[0][2]
        assert "mention" in reply_text.lower()

    def test_gc_from_non_admin_is_treated_as_a_normal_message(self, hermes_home):
        hook = importlib.import_module("group_control.hook")
        event = _group_event(
            text="/gc mode mention",
            message_id="gc-hook-2",
        )
        event.source.user_id = "9999999999@s.whatsapp.net"

        with patch.object(hook, "schedule_reply") as mock_send:
            with patch.object(hook, "ingest_message", return_value=("observe", "group", True)):
                result = hook.on_pre_gateway_dispatch(event, gateway=object())

        assert result == {"action": "skip", "reason": "group-control-observe"}
        mock_send.assert_not_called()


class TestHook:
    def test_hook_observe_skips(self, hermes_home):
        _reset_ingest_singleton()
        hook = importlib.import_module("group_control.hook")
        event = _group_event(message_id="hook-1")
        with patch.object(hook, "schedule_reply"):
            with patch.object(hook, "ingest_message", return_value=("observe", "group", True)):
                result = hook.on_pre_gateway_dispatch(event)
        assert result == {"action": "skip", "reason": "group-control-observe"}

    def test_hook_mention_ingest_fail_skips(self, hermes_home):
        _reset_ingest_singleton()
        hook = importlib.import_module("group_control.hook")
        event = _group_event(
            message_id="hook-2",
            raw_message={"botIds": [BOT_JID], "mentionedIds": [BOT_JID]},
        )
        with patch.object(hook, "schedule_ai_reply") as mock_ai:
            with patch.object(
                hook, "ingest_message", return_value=("mention", "group", False)
            ):
                result = hook.on_pre_gateway_dispatch(event)
        assert result == {"action": "skip", "reason": "group-control-mention"}
        mock_ai.assert_not_called()

    def test_dm_is_intercepted_not_passed_to_hermes(self, hermes_home):
        _reset_ingest_singleton()
        hook = importlib.import_module("group_control.hook")
        event = _group_event(
            message_id="dm-1",
            chat_id="919999911111@s.whatsapp.net",
            chat_type="dm",
        )
        with patch.object(hook, "schedule_ai_reply"):
            with patch.object(
                hook, "ingest_message", return_value=("observe", "dm", True)
            ):
                result = hook.on_pre_gateway_dispatch(event)
        assert result == {"action": "skip", "reason": "group-control-observe"}

    def test_support_mode_generates_a_reply(self, hermes_home):
        _reset_ingest_singleton()
        hook = importlib.import_module("group_control.hook")
        event = _group_event(
            text="how much is the hoodie?",
            message_id="dm-2",
            chat_id="919999922222@s.whatsapp.net",
            chat_type="dm",
        )
        gateway = type("GW", (), {"adapters": {Platform.WHATSAPP: object()}})()
        with patch.object(hook, "schedule_ai_reply") as mock_ai:
            with patch.object(
                hook, "ingest_message", return_value=("support", "dm", True)
            ):
                result = hook.on_pre_gateway_dispatch(event, gateway=gateway)
        assert result == {"action": "skip", "reason": "group-control-support"}
        mock_ai.assert_called_once()

    def test_other_platforms_pass_through_to_hermes(self):
        hook = importlib.import_module("group_control.hook")
        event = MessageEvent(
            text="hi",
            message_id="tg-1",
            source=SessionSource(
                platform=Platform.TELEGRAM,
                user_id="123",
                chat_id="123",
                chat_type="dm",
            ),
        )
        assert hook.on_pre_gateway_dispatch(event) is None


class TestPluginDiscovery:
    def test_plugin_register_and_discover(self, hermes_home):
        mod = _load_plugin_package()
        assert callable(mod.register)

        from hermes_cli.plugins import PluginManager

        pm = PluginManager()
        pm.discover_and_load(force=True)
        loaded = pm._plugins.get("group-control")
        assert loaded is not None
        assert loaded.enabled is True
        assert loaded.error is None
