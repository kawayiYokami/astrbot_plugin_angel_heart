"""Run with pytest --noconftest against real AstrBot session and event types."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot_plugin_angel_heart.core.config_manager import ConfigManager
from astrbot_plugin_angel_heart.core.runtime_task_tracker import RuntimeTaskTracker
from astrbot_plugin_angel_heart.main import AngelHeartPlugin
from astrbot_plugin_angel_heart.roles.front_desk import FrontDesk

from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.pipeline.session_status_check.stage import SessionStatusCheckStage
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import ProviderRequest

PLATFORM = PlatformMetadata(name="aiocqhttp", description="Test", id="test-platform")
GROUP = MessageSession(PLATFORM.id, MessageType.GROUP_MESSAGE, "100")
PROMPT = "Read the scheduled reminder."


@pytest.fixture
def plugin():
    instance = object.__new__(AngelHeartPlugin)
    context = SimpleNamespace(
        get_config=Mock(return_value={"provider_settings": {"wake_prefix": "!ask"}}),
        silenced_until={},
        send_message=AsyncMock(),
        debounce_manager=SimpleNamespace(clear_chat=AsyncMock()),
    )
    instance.config_manager = ConfigManager(
        {
            "access_control": {"group_chat_enhancement": True},
            "wake_interaction": {"block_unapproved_wake_non_command": True},
        }
    )
    instance.angel_context = context
    instance.context = context
    instance._runtime_tasks = RuntimeTaskTracker()
    desk = object.__new__(FrontDesk)
    desk._config_manager = instance.config_manager
    desk.context = context
    desk._check_and_handle_timeout = AsyncMock()
    desk._interrupt_running_agent = Mock()
    desk.cache_message = AsyncMock()

    async def rewrite(_chat_id, _event, request, **_kwargs):
        request.prompt = "Rebuilt group prompt"

    desk.rewrite_prompt_for_llm = AsyncMock(side_effect=rewrite)
    instance.front_desk = desk
    yield instance
    context.send_message.assert_not_awaited()


def wakeup(plugin, source="cron", session=GROUP, platform=PLATFORM):
    return AgentWakeupEvent(
        context=plugin.context,
        session=session,
        platform_meta=platform,
        prompt=PROMPT,
        source=source,
        source_id="test-job",
    )


def ordinary_message_with_cron_metadata():
    message = AstrBotMessage()
    message.type = GROUP.message_type
    message.session_id = GROUP.session_id
    message.message_id = "message"
    message.self_id = "bot"
    message.sender = MessageMember(user_id="member", nickname="Test member")
    message.message = [Plain(PROMPT)]
    message.raw_message = {"source": "cron"}
    event = AstrMessageEvent(
        PROMPT, message, PLATFORM, GROUP.session_id, event_metadata={"source": "cron"}
    )
    event.is_at_or_wake_command = True
    event.source = "cron"
    event.set_extra("source", "cron")
    return event


@pytest.mark.asyncio
async def test_cron_skips_chat_prefix_and_front_desk(plugin):
    event = wakeup(plugin)
    await plugin.smart_reply_handler(event)
    assert not event.is_stopped()
    plugin.front_desk.cache_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_cron_keeps_native_prompt(plugin):
    request = ProviderRequest(prompt=PROMPT)
    event = wakeup(plugin)
    await plugin.delegate_prompt_rewriting(event, request)
    assert request.prompt == PROMPT
    assert event.get_extra("angelheart_prompt_rewritten") is False
    plugin.front_desk.rewrite_prompt_for_llm.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["plugin", "background_task", "chat"])
async def test_other_inputs_keep_chat_policy(plugin, source):
    event = (
        ordinary_message_with_cron_metadata()
        if source == "chat"
        else wakeup(plugin, source)
    )
    request = ProviderRequest(prompt=PROMPT)
    await plugin.delegate_prompt_rewriting(event, request)
    plugin.front_desk.rewrite_prompt_for_llm.assert_awaited_once()
    assert request.prompt == "Rebuilt group prompt"
    await plugin.smart_reply_handler(event)
    assert event.is_stopped()
    plugin.front_desk.cache_message.assert_awaited_once_with(
        event.unified_msg_origin, event
    )


@pytest.mark.asyncio
async def test_muted_session_stops_cron(plugin):
    event = wakeup(plugin)
    deadline = time.time() + 60
    plugin.angel_context.silenced_until[event.unified_msg_origin] = deadline
    await plugin.smart_reply_handler(event)
    assert event.is_stopped()
    assert plugin.angel_context.silenced_until[event.unified_msg_origin] == deadline
    plugin.front_desk.cache_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_framework_disabled_session_still_stops_cron(plugin):
    event = wakeup(plugin)
    plugin.context.get_config.return_value = {
        "platform_settings": {"id_blacklist": [event.unified_msg_origin]},
    }
    plugin.context.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="test-conversation"),
    )
    pipeline_context = SimpleNamespace(
        plugin_manager=SimpleNamespace(context=plugin.context),
    )
    stage = SessionStatusCheckStage()
    await stage.initialize(pipeline_context)
    await stage.process(event)
    assert event.is_stopped()


@pytest.mark.asyncio
async def test_mute_before_delivery_still_blocks_cron_output(plugin):
    event = wakeup(plugin)
    await plugin.smart_reply_handler(event)
    assert not event.is_stopped()

    plugin.angel_context.silenced_until[event.unified_msg_origin] = time.time() + 60
    event.set_result(MessageEventResult().message("Synthetic response"))
    await plugin.strip_markdown_on_decorating_result(event)
    assert event.get_result().chain == []

    messages = {"messages": [{"type": "plain", "text": "Synthetic response"}]}
    await plugin.clean_tool_sent_text(
        event, SimpleNamespace(name="send_message_to_user"), messages
    )
    assert messages["messages"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["100", "member_100"])
async def test_cron_respects_group_id_blacklist_without_message_group(
    plugin, session_id
):
    session = MessageSession(PLATFORM.id, MessageType.GROUP_MESSAGE, session_id)
    event = wakeup(plugin, session=session)
    assert not event.get_group_id()
    plugin.context.get_config.return_value = {
        "platform_settings": {"id_blacklist": [" 100 "]},
    }
    await plugin.smart_reply_handler(event)
    assert event.is_stopped()
    plugin.front_desk.cache_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_group_id_blacklist_does_not_block_private_cron(plugin):
    session = MessageSession(PLATFORM.id, MessageType.FRIEND_MESSAGE, "100")
    event = wakeup(plugin, session=session)
    plugin.context.get_config.return_value = {
        "platform_settings": {"id_blacklist": ["100"]},
    }
    await plugin.smart_reply_handler(event)
    assert not event.is_stopped()
    plugin.front_desk.cache_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_adapter_cron_keeps_existing_policy(plugin):
    platform = PlatformMetadata(
        name="another-adapter", description="Test", id=PLATFORM.id
    )
    event = wakeup(plugin, platform=platform)
    await plugin.smart_reply_handler(event)
    assert event.is_stopped()
    plugin.front_desk.cache_message.assert_awaited_once_with(
        event.unified_msg_origin, event
    )
