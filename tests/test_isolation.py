"""Isolation guarantees. These run without a Hermes checkout — keep it that way.

If any test here fails, a customer's message can reach another customer's chat.
Treat a failure as a release blocker, not a flake.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from group_control import brain, ratelimit  # noqa: E402
from group_control import reply as reply_mod  # noqa: E402
from group_control.ratelimit import RateLimiter  # noqa: E402
from group_control.brain import (  # noqa: E402
    build_messages,
    estimate_tokens,
    plain_punctuation,
    update_memory,
)
from group_control.commands import (  # noqa: E402
    format_chat_list,
    format_doctor,
    is_admin,
    match_chats,
)
from group_control.preflight import _has_field, check_config, check_context  # noqa: E402
from group_control.redact import redact, redact_facts  # noqa: E402
from group_control.config import GroupControlConfig  # noqa: E402
from group_control.storage import ChatStore, Storage  # noqa: E402

CHAT_A = "120363000000000001@g.us"
CHAT_B = "120363000000000002@g.us"
DM_C = "15550001111@s.whatsapp.net"
DM_D = "15550002222@s.whatsapp.net"

SECRET = "PINEAPPLE-7731-DO-NOT-LEAK"


def _config(tmp_path: Path) -> GroupControlConfig:
    return GroupControlConfig(
        db_path=tmp_path / "data.db",
        media_dir=tmp_path / "media",
        knowledge_dir=tmp_path / "business",
        media_max_mb=50,
        default_mode_group="observe",
        default_mode_dm="support",
        admins={"15551234567"},
        history_limit=30,
        summary_batch=20,
        context_budget_tokens=90000,
        reply_delay_s=4.0,
        reply_max_wait_s=15.0,
        max_replies_per_chat=6,
        max_replies_overall=20,
        max_reply_tokens=200,
        reasoning_effort="none",
        llm_base_url="",
        llm_api_key="",
        llm_model="test",
    )


def _write(store: Storage, chat_id: str, body: str, n: int = 0) -> None:
    ts = f"2026-08-10T00:00:{n:02d}+00:00"
    chat_type = "group" if chat_id.endswith("@g.us") else "dm"
    store.upsert_chat(chat_id, chat_id, chat_type, "observe", ts)
    store.insert_message(
        {
            "message_id": f"{chat_id}-{n}",
            "group_jid": chat_id,
            "sender_jid": "sender@s.whatsapp.net",
            "sender_name": "Customer",
            "body": body,
            "ts": ts,
            "msg_type": "text",
            "has_media": 0,
            "media_path": None,
            "mime_type": None,
            "media_size": None,
        }
    )


@pytest.fixture
def store(tmp_path):
    return Storage(tmp_path / "data.db")


class TestChatStoreScoping:
    def test_reads_only_its_own_chat(self, store):
        _write(store, CHAT_A, "hello from A", 1)
        _write(store, CHAT_B, "hello from B", 2)

        bodies = [m["body"] for m in ChatStore(store, CHAT_A).recent_messages()]
        assert bodies == ["hello from A"]

    def test_same_sender_in_two_chats_stays_split(self, store):
        _write(store, CHAT_A, "quoted 500 for A", 1)
        _write(store, DM_C, "quoted 900 in DM", 2)

        assert [m["body"] for m in ChatStore(store, DM_C).recent_messages()] == [
            "quoted 900 in DM"
        ]

    def test_requires_a_chat_id(self, store):
        with pytest.raises(ValueError):
            ChatStore(store, "")

    def test_no_method_accepts_a_chat_id(self, store):
        """The capability boundary: nothing on ChatStore takes a chat to read."""
        import inspect

        for name, member in inspect.getmembers(ChatStore, inspect.isfunction):
            if name.startswith("__"):
                continue
            params = set(inspect.signature(member).parameters)
            assert not (params & {"chat_id", "jid", "group_jid"}), (
                f"ChatStore.{name} takes a chat id — isolation boundary broken"
            )


class TestPromptLeak:
    """Assert on the assembled prompt: the last artifact before the model."""

    @pytest.mark.parametrize(
        "leaky_chat,other_chat",
        [
            (CHAT_A, CHAT_B),  # group -> group
            (DM_C, DM_D),  # dm -> dm
            (DM_C, CHAT_A),  # dm -> group
            (CHAT_A, DM_C),  # group -> dm
        ],
    )
    def test_secret_never_reaches_another_chat(self, store, tmp_path, leaky_chat, other_chat):
        _write(store, leaky_chat, f"my card number is {SECRET}", 1)
        _write(store, other_chat, "what are your delivery times?", 2)

        messages = build_messages(ChatStore(store, other_chat), _config(tmp_path))

        blob = " ".join(m["content"] for m in messages)
        assert SECRET not in blob
        assert "delivery times" in blob

    def test_own_chat_history_is_present(self, store, tmp_path):
        _write(store, CHAT_A, "do you ship to Pune?", 1)
        messages = build_messages(ChatStore(store, CHAT_A), _config(tmp_path))
        assert any("ship to Pune" in m["content"] for m in messages)
        assert messages[0]["role"] == "system"


class TestAdminGate:
    def test_empty_admin_list_allows_nobody(self):
        assert is_admin("15551234567@s.whatsapp.net", set()) is False

    def test_listed_admin_allowed(self):
        assert is_admin("15551234567@s.whatsapp.net", {"15551234567"}) is True

    def test_stranger_rejected(self):
        assert is_admin("19998887777@s.whatsapp.net", {"15551234567"}) is False

    def test_blank_sender_rejected(self):
        assert is_admin("", {"15551234567"}) is False


class TestDefaultModes:
    def test_dm_answers_group_stays_silent(self, tmp_path):
        cfg = _config(tmp_path)
        assert cfg.default_mode("dm") == "support"
        assert cfg.default_mode("group") == "observe"


class TestAdminConsole:
    """Cross-chat admin views may show metadata, never message content."""

    def test_chat_list_never_contains_message_bodies(self, store):
        _write(store, CHAT_A, f"my card number is {SECRET}", 1)
        _write(store, DM_C, "another private thing", 2)

        listing = format_chat_list(store.list_chats())

        assert SECRET not in listing
        assert "another private thing" not in listing
        assert "2 chats" in listing.lower() or "Chats (2)" in listing

    def test_list_reports_mode_and_counts(self, store):
        _write(store, CHAT_A, "hi", 1)
        _write(store, CHAT_A, "again", 2)
        listing = format_chat_list(store.list_chats())
        assert "observe" in listing
        assert "2 msgs" in listing

    def test_match_by_phone_digits(self, store):
        _write(store, DM_C, "hello", 1)
        _write(store, CHAT_A, "hello", 2)
        hits = match_chats(store.list_chats(), "15550001111")
        assert [h["jid"] for h in hits] == [DM_C]

    def test_match_by_name_fragment(self, store):
        ts = "2026-08-10T00:00:00+00:00"
        store.upsert_chat(CHAT_A, "Retail Buyers", "group", "observe", ts)
        hits = match_chats(store.list_chats(), "retail")
        assert [h["jid"] for h in hits] == [CHAT_A]

    def test_unknown_target_matches_nothing(self, store):
        _write(store, DM_C, "hello", 1)
        assert match_chats(store.list_chats(), "nobody-by-that-name") == []

    def test_notes_reach_the_prompt_of_their_own_chat_only(self, store, tmp_path):
        _write(store, DM_C, "hi", 1)
        _write(store, DM_D, "hi", 2)
        store.set_notes(DM_C, "wants bulk pricing")

        mine = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        theirs = build_messages(ChatStore(store, DM_D), _config(tmp_path))

        assert any("wants bulk pricing" in m["content"] for m in mine)
        assert not any("wants bulk pricing" in m["content"] for m in theirs)


class TestRollingSummary:
    def test_summary_is_per_chat(self, store, tmp_path):
        _write(store, DM_C, "hi", 1)
        _write(store, DM_D, "hi", 2)
        ChatStore(store, DM_C).save_summary(f"customer mentioned {SECRET}", 1)

        mine = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        theirs = build_messages(ChatStore(store, DM_D), _config(tmp_path))

        assert any(SECRET in m["content"] for m in mine)
        assert not any(SECRET in m["content"] for m in theirs)

    def test_summarised_messages_drop_out_of_the_window(self, store, tmp_path):
        for i in range(1, 6):
            _write(store, DM_C, f"message {i}", i)

        chat = ChatStore(store, DM_C)
        rows = chat.messages_since_summary()
        chat.save_summary("they asked about hoodies", int(rows[2]["id"]))

        remaining = [m["body"] for m in chat.messages_since_summary()]
        assert remaining == ["message 4", "message 5"]

        blob = " ".join(
            m["content"] for m in build_messages(chat, _config(tmp_path))
        )
        assert "they asked about hoodies" in blob
        assert "message 1" not in blob
        assert "message 5" in blob

    def test_backlog_below_threshold_does_nothing(self, store, tmp_path):
        for i in range(1, 6):
            _write(store, DM_C, f"message {i}", i)
        chat = ChatStore(store, DM_C)

        cfg = dataclasses.replace(_config(tmp_path), history_limit=20, summary_batch=20)
        assert update_memory(chat, cfg) is False
        assert chat.summary() == ("", 0)

    def test_failed_call_leaves_history_intact(self, store, tmp_path, monkeypatch):
        for i in range(1, 12):
            _write(store, DM_C, f"message {i}", i)
        chat = ChatStore(store, DM_C)
        cfg = dataclasses.replace(_config(tmp_path), history_limit=5, summary_batch=5)

        monkeypatch.setattr(brain, "_chat_completion", lambda *a, **k: None)
        assert update_memory(chat, cfg) is False
        assert chat.summary() == ("", 0)
        assert chat.unsummarized_count() == 11

    def test_unparseable_output_changes_nothing(self, store, tmp_path, monkeypatch):
        for i in range(1, 12):
            _write(store, DM_C, f"message {i}", i)
        chat = ChatStore(store, DM_C)
        cfg = dataclasses.replace(_config(tmp_path), history_limit=5, summary_batch=5)

        monkeypatch.setattr(brain, "_chat_completion", lambda *a, **k: "sorry, no JSON here")
        assert update_memory(chat, cfg) is False
        assert chat.facts() == {}

    def test_successful_update_stores_facts_and_advances_pointer(
        self, store, tmp_path, monkeypatch
    ):
        for i in range(1, 12):
            _write(store, DM_C, f"message {i}", i)
        chat = ChatStore(store, DM_C)
        cfg = dataclasses.replace(_config(tmp_path), history_limit=5, summary_batch=5)

        monkeypatch.setattr(
            brain,
            "_chat_completion",
            lambda *a, **k: '```json\n{"facts": {"name": "Priya", "sizes": "L"},'
            ' "summary": "they want a hoodie"}\n```',
        )
        assert update_memory(chat, cfg) is True

        text, through_id = chat.summary()
        assert text == "they want a hoodie"
        assert through_id > 0
        assert chat.facts() == {"name": "Priya", "sizes": "L"}
        assert chat.unsummarized_count() == 5

    def test_facts_are_per_chat(self, store, tmp_path, monkeypatch):
        _write(store, DM_C, "hi", 1)
        _write(store, DM_D, "hi", 2)
        ChatStore(store, DM_C).save_memory("", 0, {"address": f"flat {SECRET}"})

        mine = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        theirs = build_messages(ChatStore(store, DM_D), _config(tmp_path))

        assert any(SECRET in m["content"] for m in mine)
        assert not any(SECRET in m["content"] for m in theirs)


class TestPromptCost:
    def test_dm_history_omits_repeated_sender_name(self, store, tmp_path):
        """The profile line names the customer once; lines stay bare."""
        ts = "2026-08-10T00:00:00+00:00"
        store.upsert_chat(DM_C, DM_C, "dm", "support", ts, "Priya", "15550001111")
        _write(store, DM_C, "is the hoodie in stock?", 1)

        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        history = [m for m in messages if m["role"] == "user"]

        assert history[-1]["content"] == "is the hoodie in stock?"
        assert any("Priya" in m["content"] for m in messages if m["role"] == "system")

    def test_group_history_keeps_speaker_names(self, store, tmp_path):
        _write(store, CHAT_A, "who is handling this?", 1)
        messages = build_messages(ChatStore(store, CHAT_A), _config(tmp_path))
        assert any(m["content"].startswith("Customer:") for m in messages)


class TestRedaction:
    """Payment and credential data must never reach stored memory."""

    def test_card_number_is_removed(self):
        assert "4539578763621486" not in redact("my card is 4539 5787 6362 1486")
        assert "[redacted]" in redact("my card is 4539 5787 6362 1486")

    def test_order_and_phone_numbers_survive(self):
        # Not Luhn-valid, so not a card — must not be eaten.
        assert "919999900000" in redact("call me on 919999900000")
        assert "1234567890123" in redact("order 1234567890123 please")

    def test_secrets_by_keyword_are_removed(self):
        for text in ("cvv 123", "pin: 4321", "otp is 998211", "password hunter2"):
            assert "[redacted]" in redact(text)

    def test_facts_are_scrubbed_recursively(self):
        cleaned = redact_facts(
            {
                "address": "flat 402, card 4539 5787 6362 1486",
                "open_items": ["send samples", "otp is 111222"],
                "quantity": 25,
            }
        )
        assert "4539" not in cleaned["address"]
        assert "[redacted]" in cleaned["open_items"][1]
        assert cleaned["quantity"] == 25


class TestContextBudget:
    def test_prompt_never_exceeds_the_ceiling(self, store, tmp_path):
        long_line = "x" * 400
        for i in range(1, 200):
            _write(store, DM_C, f"{long_line} {i}", i)

        cfg = dataclasses.replace(
            _config(tmp_path), history_limit=500, context_budget_tokens=2000
        )
        messages = build_messages(ChatStore(store, DM_C), cfg)

        assert estimate_tokens(messages) <= 2000

    def test_newest_message_and_system_prompt_always_survive(self, store, tmp_path):
        for i in range(1, 60):
            _write(store, DM_C, "y" * 400 + f" {i}", i)

        cfg = dataclasses.replace(
            _config(tmp_path), history_limit=500, context_budget_tokens=1200
        )
        messages = build_messages(ChatStore(store, DM_C), cfg)

        assert messages[0]["role"] == "system"
        assert messages[-1]["content"].endswith(" 59")

    def test_under_budget_is_left_alone(self, store, tmp_path):
        _write(store, DM_C, "short question", 1)
        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        assert any("short question" in m["content"] for m in messages)


class TestBoundaryDiscipline:
    """Guards against a future edit quietly opening a cross-chat door."""

    def _source(self, name: str) -> str:
        return (
            Path(__file__).resolve().parents[1] / "group_control" / name
        ).read_text(encoding="utf-8")

    def test_reply_path_cannot_reach_cross_chat_reads(self):
        forbidden = ("list_chats", "get_profile(", "messages_after(", "Storage(")
        for module in ("brain.py", "knowledge.py", "redact.py"):
            source = self._source(module)
            for name in forbidden:
                assert name not in source, (
                    f"{module} references {name} — the reply path must go "
                    f"through ChatStore only"
                )

    def test_reply_path_never_logs_message_content(self):
        import re

        for module in ("brain.py", "reply.py", "hook.py"):
            for call in re.findall(r"logger\.\w+\((.*?)\)", self._source(module), re.S):
                lowered = call.lower()
                for banned in ("body", "reply.text", "event.text", "message.content"):
                    assert banned not in lowered, (
                        f"{module} logs message content ({banned}) — logs are "
                        f"shared across every chat"
                    )


class TestPreflight:
    """Load-time checks. Fatal problems must stop the plugin loading at all."""

    def test_missing_register_hook_is_fatal(self):
        class Ctx:
            def register_command(self, *a, **k):
                pass

        assert any("register_hook" in p for p in check_context(Ctx()))

    def test_complete_context_passes(self):
        class Ctx:
            def register_hook(self, *a, **k):
                pass

            def register_command(self, *a, **k):
                pass

        assert check_context(Ctx()) == []

    def test_dataclass_fields_are_not_reported_missing(self):
        """Regression: hasattr() is False for a dataclass field with no default.

        The first version of check_api used hasattr and declared every required
        field on MessageEvent/SessionSource missing, which would have refused
        to load a working plugin.
        """
        import dataclasses

        @dataclasses.dataclass
        class Fake:
            text: str
            source: object

        assert hasattr(Fake, "text") is False
        assert _has_field(Fake, "text") is True
        assert _has_field(Fake, "source") is True
        assert _has_field(Fake, "nonexistent") is False

    def test_plain_class_attributes_still_detected(self):
        class Plain:
            TEXT = "text"

        assert _has_field(Plain, "TEXT") is True
        assert _has_field(Plain, "VIDEO") is False

    def test_empty_admin_list_warns(self, tmp_path):
        cfg = dataclasses.replace(_config(tmp_path), admins=set())
        assert any("admins is empty" in w for w in check_config(cfg))

    def test_unconfigured_llm_warns(self, tmp_path):
        assert any("will never reply" in w for w in check_config(_config(tmp_path)))

    def test_missing_knowledge_folder_warns(self, tmp_path):
        assert any("business information" in w for w in check_config(_config(tmp_path)))

    def test_fully_configured_is_quiet(self, tmp_path):
        (tmp_path / "business").mkdir()
        (tmp_path / "business" / "faq.md").write_text("delivery is 3 days")
        cfg = dataclasses.replace(
            _config(tmp_path), llm_base_url="http://x/v1", llm_api_key="k"
        )
        assert check_config(cfg) == []


class TestDoctor:
    def test_reports_health_without_leaking_messages(self, store, tmp_path):
        _write(store, DM_C, f"secret thing {SECRET}", 1)
        _write(store, CHAT_A, "hello", 2)
        store.set_chat_mode(DM_C, "support", "2026-08-10T00:00:00+00:00")

        report = format_doctor(_config(tmp_path), store.list_chats(), [], "support")

        assert SECRET not in report
        assert "Chats: 2" in report
        assert "1 answering" in report

    def test_warns_when_replies_are_off(self, store, tmp_path):
        report = format_doctor(_config(tmp_path), [], check_config(_config(tmp_path)), "observe")
        assert "OFF" in report


class TestMediaMessages:
    """A voice note or photo is an event even when it carries no text."""

    def _media(self, store, chat_id, msg_type, body, n):
        ts = f"2026-08-10T00:00:{n:02d}+00:00"
        store.upsert_chat(chat_id, chat_id, "dm", "support", ts)
        store.insert_message(
            {
                "message_id": f"{chat_id}-{msg_type}-{n}",
                "group_jid": chat_id,
                "sender_jid": "sender@s.whatsapp.net",
                "sender_name": "Customer",
                "body": body,
                "ts": ts,
                "msg_type": msg_type,
                "has_media": 1,
                "media_path": "/tmp/x",
                "mime_type": None,
                "media_size": 1,
            }
        )

    def test_untranscribed_voice_note_still_reaches_the_model(self, store, tmp_path):
        self._media(store, DM_C, "voice", "", 1)
        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        assert any("voice message" in m["content"] for m in messages)

    def test_transcribed_voice_note_keeps_its_text(self, store, tmp_path):
        self._media(store, DM_C, "voice", "do you ship to Pune", 1)
        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        assert any("ship to Pune" in m["content"] for m in messages)

    def test_photo_without_caption_is_visible(self, store, tmp_path):
        self._media(store, DM_C, "photo", "", 1)
        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        assert any("[photo]" in m["content"] for m in messages)

    def test_system_prompt_explains_the_placeholders(self, store, tmp_path):
        self._media(store, DM_C, "voice", "", 1)
        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        assert "ask them to type it" in messages[0]["content"]


class TestRateLimit:
    def test_per_chat_cap_stops_a_storm(self):
        limiter = RateLimiter(per_chat=3, overall=100)
        assert [limiter.allow("a") for _ in range(5)] == [True, True, True, False, False]

    def test_one_chat_cannot_silence_another(self):
        limiter = RateLimiter(per_chat=2, overall=100)
        [limiter.allow("a") for _ in range(3)]
        assert limiter.allow("b") is True

    def test_global_cap_applies_across_chats(self):
        limiter = RateLimiter(per_chat=100, overall=3)
        assert [limiter.allow(str(i)) for i in range(5)] == [
            True,
            True,
            True,
            False,
            False,
        ]

    def test_window_expiry_lets_traffic_resume(self, monkeypatch):
        limiter = RateLimiter(per_chat=1, overall=10, window_s=60)
        assert limiter.allow("a") is True
        assert limiter.allow("a") is False

        real = ratelimit.time.monotonic
        monkeypatch.setattr(ratelimit.time, "monotonic", lambda: real() + 61)
        assert limiter.allow("a") is True


class TestEchoGuard:
    def test_our_own_words_coming_back_are_recognised(self, store):
        _write(store, DM_C, "hi", 1)
        store.insert_message(
            {
                "message_id": "bot-1",
                "group_jid": DM_C,
                "sender_jid": "__bot__",
                "sender_name": "",
                "body": "The black hoodie is Rs 1499.",
                "ts": "2026-08-10T00:00:05+00:00",
                "msg_type": "text",
                "has_media": 0,
                "media_path": None,
                "mime_type": None,
                "media_size": None,
            }
        )
        assert ChatStore(store, DM_C).last_bot_reply() == "The black hoodie is Rs 1499."

    def test_no_reply_yet_means_no_false_positive(self, store):
        _write(store, DM_C, "hi", 1)
        assert ChatStore(store, DM_C).last_bot_reply() == ""

    def test_last_reply_is_per_chat(self, store):
        _write(store, DM_C, "hi", 1)
        _write(store, DM_D, "hi", 2)
        store.insert_message(
            {
                "message_id": "bot-c",
                "group_jid": DM_C,
                "sender_jid": "__bot__",
                "sender_name": "",
                "body": "only in C",
                "ts": "2026-08-10T00:00:05+00:00",
                "msg_type": "text",
                "has_media": 0,
                "media_path": None,
                "mime_type": None,
                "media_size": None,
            }
        )
        assert ChatStore(store, DM_D).last_bot_reply() == ""


class TestBurstDebounce:
    """Three quick messages must produce one reply, built from all three."""

    def test_burst_produces_a_single_reply_with_full_context(self, store, tmp_path):
        import asyncio

        sent: list[str] = []
        seen_context: list[int] = []

        class Adapter:
            async def send(self, chat_id, text):
                sent.append(text)

        gateway = type("GW", (), {"adapters": {"whatsapp": Adapter()}})()
        event = type(
            "E",
            (),
            {"source": type("S", (), {"platform": "whatsapp", "chat_id": DM_C})()},
        )()

        def build():
            chat = ChatStore(store, DM_C)
            msgs = build_messages(chat, _config(tmp_path))
            seen_context.append(sum(1 for m in msgs if m["role"] == "user"))
            return brain.Reply(text="one answer", tokens_in=1, tokens_out=1)

        async def scenario():
            for i in (1, 2, 3):
                _write(store, DM_C, f"part {i}", i)
                reply_mod.schedule_ai_reply(
                    gateway, event, build=build, delay_s=0.05
                )
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.4)

        asyncio.run(scenario())

        assert sent == ["one answer"]
        assert seen_context == [3]

    def test_nonstop_typist_is_still_answered(self, store, tmp_path):
        """Debounce alone would starve — the burst deadline must fire."""
        import asyncio

        sent: list[str] = []

        class Adapter:
            async def send(self, chat_id, text):
                sent.append(text)

        gateway = type("GW", (), {"adapters": {"whatsapp": Adapter()}})()
        event = type(
            "E",
            (),
            {"source": type("S", (), {"platform": "whatsapp", "chat_id": DM_D})()},
        )()

        def build():
            return brain.Reply(text="answered anyway", tokens_in=1, tokens_out=1)

        answered_while_typing = []

        async def scenario():
            # A message every 30ms — the 100ms debounce is reset every time and
            # can never expire on its own, so only the 300ms deadline can fire.
            for i in range(1, 34):
                _write(store, DM_D, f"part {i}", i)
                reply_mod.schedule_ai_reply(
                    gateway, event, build=build, delay_s=0.1, max_wait_s=0.3
                )
                await asyncio.sleep(0.03)
                if sent and not answered_while_typing:
                    answered_while_typing.append(i)

        asyncio.run(scenario())

        assert answered_while_typing, (
            "the customer was still typing and never got an answer — "
            "the burst deadline did not fire"
        )


def test_only_storage_imports_sqlite3():
    """One SQL surface. If this fails, someone opened a second door."""
    package = Path(__file__).resolve().parents[1] / "group_control"
    offenders = [
        path.name
        for path in sorted(package.glob("*.py"))
        if path.name != "storage.py" and "sqlite3" in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], f"sqlite3 used outside storage.py: {offenders}"


class TestLidResolution:
    """WhatsApp increasingly sends @lid ids whose digits are not a phone number."""

    def _phone_of(self):
        # ingest imports gateway modules, so pull the function without them.
        import importlib.util

        src = (
            Path(__file__).resolve().parents[1] / "group_control" / "ingest.py"
        ).read_text(encoding="utf-8")
        start = src.index("def _phone_of(")
        end = src.index("def ingest_message(")
        ns = {"expand_whatsapp_identifiers": self._fake_expand}
        exec(compile(src[start:end], "ingest_phone", "exec"), ns)
        return ns["_phone_of"]

    @staticmethod
    def _fake_expand(jid):
        return {"187385665040456", "918870764795"} if "187385665040456" in jid else set()

    def test_plain_phone_jid_passes_through(self):
        assert self._phone_of()("919999900000@s.whatsapp.net") == "919999900000"

    def test_lid_resolves_to_the_real_number(self):
        assert self._phone_of()("187385665040456@lid") == "918870764795"

    def test_unresolvable_lid_yields_nothing_rather_than_the_lid(self):
        assert self._phone_of()("999999999999999@lid") == ""

    def test_group_jid_is_not_a_phone(self):
        assert self._phone_of()("120363000000000001@g.us") == ""


class TestPlainPunctuation:
    """No em or en dashes reach the customer. The prompt asks; this enforces."""

    def test_em_dash_becomes_a_comma(self):
        assert plain_punctuation(
            "We're OLLI — an AI fashion platform."
        ) == "We're OLLI, an AI fashion platform."

    def test_en_dash_too(self):
        assert "–" not in plain_punctuation("Trial – 499 rupees")

    def test_no_double_punctuation(self):
        assert plain_punctuation("Sure. — I'll check.") == "Sure. I'll check."

    def test_no_line_starting_on_a_comma(self):
        assert plain_punctuation("Plans:\n— Trial\n— Basic") == "Plans:\nTrial\nBasic"

    def test_hyphens_and_minus_signs_are_left_alone(self):
        assert plain_punctuation("ghost-mannequin, 9:16, e-commerce") == (
            "ghost-mannequin, 9:16, e-commerce"
        )

    def test_ordinary_text_is_untouched(self):
        assert plain_punctuation("Yes, we deliver to Chennai.") == (
            "Yes, we deliver to Chennai."
        )

    def test_system_prompt_contains_no_dashes(self):
        from group_control import brain as b

        for prompt in (b._SYSTEM, b._MEMORY_PROMPT):
            for dash in "‒–—―":
                assert dash not in prompt, "the prompt models the habit it forbids"

    def test_system_prompt_asks_for_warmth_and_simple_words(self):
        from group_control import brain as b

        lowered = b._SYSTEM.lower()
        assert "warm" in lowered, "warmth must not be limited to the first message"
        assert "simple" in lowered or "everyday" in lowered
        assert "jargon" in lowered
        assert "same language" in lowered, "should mirror the customer's own language"
        assert "professional" in lowered
        assert "no emoji" in lowered or "not use emoji" in lowered

    def test_system_prompt_forbids_claiming_to_be_human(self):
        """Sound human, but a direct question must get an honest answer."""
        from group_control import brain as b

        lowered = b._SYSTEM.lower()
        assert "never claim to be human" in lowered
        assert "ai assistant" in lowered

    def test_first_contact_asks_the_bot_to_name_itself(self):
        from group_control import brain as b

        lowered = b._FIRST_CONTACT.lower()
        assert "your own name" in lowered or "give your name" in lowered


class TestTypingIndicator:
    """The customer should see 'typing…' while we think."""

    def _run(self, adapter):
        import asyncio

        event = type(
            "E", (), {"source": type("S", (), {"platform": "whatsapp", "chat_id": DM_C})()}
        )()
        gateway = type("GW", (), {"adapters": {"whatsapp": adapter}})()

        async def scenario():
            reply_mod.schedule_ai_reply(
                gateway,
                event,
                build=lambda: brain.Reply(text="done", tokens_in=1, tokens_out=1),
                delay_s=0.01,
            )
            await asyncio.sleep(0.25)

        asyncio.run(scenario())

    def test_typing_is_sent_before_the_reply(self):
        events = []

        class Adapter:
            async def send_typing(self, chat_id):
                events.append(("typing", chat_id))

            async def send(self, chat_id, text):
                events.append(("send", text))

        self._run(Adapter())
        kinds = [e[0] for e in events]
        assert kinds[0] == "typing", "typing must come first"
        assert "send" in kinds
        assert kinds.index("typing") < kinds.index("send")

    def test_adapter_without_typing_still_replies(self):
        sent = []

        class Adapter:  # e.g. a platform with no presence support
            async def send(self, chat_id, text):
                sent.append(text)

        self._run(Adapter())
        assert sent == ["done"]

    def test_failing_typing_never_costs_the_reply(self):
        sent = []

        class Adapter:
            async def send_typing(self, chat_id):
                raise RuntimeError("bridge busy")

            async def send(self, chat_id, text):
                sent.append(text)

        self._run(Adapter())
        assert sent == ["done"], "a failed typing indicator must not block the answer"


class TestFirstContact:
    """The very first message in a chat gets a warm-opener instruction."""

    def test_first_message_gets_the_opener_instruction(self, store, tmp_path):
        _write(store, DM_C, "hi", 1)
        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        assert any("first message from this person" in m["content"] for m in messages)

    def test_second_message_does_not_repeat_it(self, store, tmp_path):
        _write(store, DM_C, "hi", 1)
        _write(store, DM_C, "still there?", 2)
        messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        assert not any(
            "first message from this person" in m["content"] for m in messages
        )

    def test_the_instruction_never_crosses_to_another_chat(self, store, tmp_path):
        _write(store, DM_C, "hi", 1)  # DM_C's first message
        _write(store, DM_D, "hi", 1)  # DM_D's first message too, separately
        _write(store, DM_D, "still here", 2)  # now DM_D is past its first message

        c_messages = build_messages(ChatStore(store, DM_C), _config(tmp_path))
        d_messages = build_messages(ChatStore(store, DM_D), _config(tmp_path))

        assert any("first message from this person" in m["content"] for m in c_messages)
        assert not any(
            "first message from this person" in m["content"] for m in d_messages
        )


class TestFastFactCapture:
    """A name or city given up front should not wait for a full batch."""

    def test_first_exchange_triggers_a_peek_even_below_batch_size(
        self, store, tmp_path, monkeypatch
    ):
        _write(store, DM_C, "Hi, I'm Priya from Chennai", 1)
        store.insert_message(
            {
                "message_id": "bot-1",
                "group_jid": DM_C,
                "sender_jid": "__bot__",
                "sender_name": "",
                "body": "Hey Priya! Good to hear from Chennai.",
                "ts": "2026-08-10T00:00:01+00:00",
                "msg_type": "text",
                "has_media": 0,
                "media_path": None,
                "mime_type": None,
                "media_size": None,
            }
        )
        chat = ChatStore(store, DM_C)
        cfg = dataclasses.replace(_config(tmp_path), history_limit=20, summary_batch=20)

        monkeypatch.setattr(
            brain,
            "_chat_completion",
            lambda *a, **k: '{"facts": {"name": "Priya", "city": "Chennai"}, "summary": ""}',
        )
        assert update_memory(chat, cfg) is True
        assert chat.facts() == {"name": "Priya", "city": "Chennai"}

    def test_the_peek_does_not_force_the_summary_to_advance(
        self, store, tmp_path, monkeypatch
    ):
        _write(store, DM_C, "Hi, I'm Priya", 1)
        store.insert_message(
            {
                "message_id": "bot-1",
                "group_jid": DM_C,
                "sender_jid": "__bot__",
                "sender_name": "",
                "body": "Hey Priya!",
                "ts": "2026-08-10T00:00:01+00:00",
                "msg_type": "text",
                "has_media": 0,
                "media_path": None,
                "mime_type": None,
                "media_size": None,
            }
        )
        chat = ChatStore(store, DM_C)
        cfg = dataclasses.replace(_config(tmp_path), history_limit=20, summary_batch=20)

        monkeypatch.setattr(
            brain, "_chat_completion", lambda *a, **k: '{"facts": {"name": "Priya"}}'
        )
        update_memory(chat, cfg)
        _, through_id = chat.summary()
        assert through_id == 0, "the rolling window should not be forced open early"

    def test_ordinary_chats_still_wait_for_the_full_batch(self, store, tmp_path):
        for i in range(1, 4):
            _write(store, DM_C, f"message {i}", i)
        chat = ChatStore(store, DM_C)
        cfg = dataclasses.replace(_config(tmp_path), history_limit=20, summary_batch=20)
        assert update_memory(chat, cfg) is False

    def test_fast_capture_is_per_chat_and_cannot_leak(self, store, tmp_path, monkeypatch):
        _write(store, DM_C, f"my card number is {SECRET}", 1)
        store.insert_message(
            {
                "message_id": "bot-c",
                "group_jid": DM_C,
                "sender_jid": "__bot__",
                "sender_name": "",
                "body": "got it",
                "ts": "2026-08-10T00:00:01+00:00",
                "msg_type": "text",
                "has_media": 0,
                "media_path": None,
                "mime_type": None,
                "media_size": None,
            }
        )
        _write(store, DM_D, "hi", 1)

        c_chat, d_chat = ChatStore(store, DM_C), ChatStore(store, DM_D)
        cfg = dataclasses.replace(_config(tmp_path), history_limit=20, summary_batch=20)

        monkeypatch.setattr(
            brain, "_chat_completion", lambda *a, **k: '{"facts": {"name": "test"}}'
        )
        update_memory(c_chat, cfg)

        d_prompt = " ".join(m["content"] for m in build_messages(d_chat, cfg))
        assert SECRET not in d_prompt
