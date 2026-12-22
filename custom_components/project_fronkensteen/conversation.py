"""The Dispatcher as a conversation agent.

Choose it as the conversation agent of an assistant (Settings -> Voice
assistants), for example the one a remote control uses. For every question it
asks pyscript.agent_dispatch which persona is on duty, passes the question to
that agent and returns its answer. One question, one agent: the device shows
this answer, and an automation can speak the same one (assist_tts_reroute.yaml)
from the event fired here.

Before v2.0.0 of that blueprint the device's own agent answered first and the
dispatcher's agent was asked again, so an action could be carried out twice.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from typing import Any, Literal

from homeassistant.components import conversation
from homeassistant.components.conversation import (
    AssistantContent,
    ChatLog,
    ConversationEntity,
    ConversationEntityFeature,
    ConversationInput,
    ConversationResult,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent
from homeassistant.helpers.entity_platform import AddEntitiesCallback

_LOGGER = logging.getLogger(__name__)

# Fired after every answer. Data: question, answer, error, handled_by
# ("agent" or "home_assistant"), agent, persona, tts_engine, tts_voice,
# device_id, satellite_id, conversation_id, language.
EVENT_ANSWER = "project_fronkensteen_answer"

DISPATCH_SERVICE = ("pyscript", "agent_dispatch")
SENSOR_SERVICE = ("pyscript", "set_sensor_value")
DISPATCH_TIMEOUT = 5
LAST_SATELLITE = "sensor.ai_last_satellite"
LOCAL_FIRST = "input_boolean.ai_dispatcher_local_first"

# Home Assistant leaves these to an LLM agent as well when an assistant
# prefers local commands (assist_pipeline, _async_local_fallback_intent_filter).
NOT_LOCAL = ("HassGetState", "HassMediaSearchAndPlay")

# Directions for the voice, such as "[excited]". They belong in the speech, not
# on a screen.
VOICE_TAG = re.compile(r"\s*\[[^\[\]]{1,60}\]")


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the agent."""
    async_add_entities([DispatcherAgent(entry.entry_id)])


class DispatcherAgent(ConversationEntity):
    """Passes every question to the agent the dispatcher picks."""

    _attr_name = "Fronkensteen Dispatcher"
    _attr_icon = "mdi:account-switch"
    _attr_supported_features = ConversationEntityFeature.CONTROL

    def __init__(self, entry_id: str) -> None:
        """Initialize the agent."""
        self._attr_unique_id = f"{entry_id}_dispatcher"

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Every language: the chosen agent decides."""
        return MATCH_ALL

    async def _async_handle_message(
        self, user_input: ConversationInput, chat_log: ChatLog
    ) -> ConversationResult:
        """Answer one question with one agent."""
        local = self.hass.states.get(LOCAL_FIRST)
        if local is not None and local.state == "on":
            if (response := await self._async_try_local(user_input, chat_log)) is not None:
                result = ConversationResult(
                    response=response, conversation_id=chat_log.conversation_id
                )
                chat_log.async_add_assistant_content_without_tools(
                    AssistantContent(
                        agent_id=conversation.HOME_ASSISTANT_AGENT, content=_speech(result)
                    )
                )
                self._fire(user_input, result, "home_assistant", {})
                return result

        choice = await self._async_dispatch(user_input)

        if not user_input.device_id:
            # No satellite asked this. A stale "last satellite" would make the
            # one that was used before react to the answer (reactive banter).
            await self._async_call(
                SENSOR_SERVICE, {"entity_id": LAST_SATELLITE, "value": ""}, response=False
            )

        # Home Assistant 2025.7 doesn't know the satellite ID yet.
        satellite = {}
        if "satellite_id" in inspect.signature(conversation.async_converse).parameters:
            satellite["satellite_id"] = user_input.satellite_id

        result = await conversation.async_converse(
            self.hass,
            text=user_input.text,
            conversation_id=chat_log.conversation_id,
            context=user_input.context,
            language=user_input.language,
            agent_id=choice["agent"],
            device_id=user_input.device_id,
            **satellite,
            extra_system_prompt=user_input.extra_system_prompt,
        )
        self._fire(user_input, result, "agent", choice)
        if not user_input.device_id:
            # Shown as text. The event has the original, for the voice.
            if (text := VOICE_TAG.sub("", _speech(result)).strip()) != _speech(result) and text:
                result.response.async_set_speech(text)
        return result

    async def _async_try_local(
        self, user_input: ConversationInput, chat_log: ChatLog
    ) -> intent.IntentResponse | None:
        """Let Home Assistant carry out a command it understands."""
        args: list[Any] = [self.hass, user_input]
        # The chat log parameter came after 2025.7.
        if "chat_log" in inspect.signature(conversation.async_handle_intents).parameters:
            args.append(chat_log)
        try:
            return await conversation.async_handle_intents(
                *args, intent_filter=lambda found: found.intent.name in NOT_LOCAL
            )
        except Exception:  # noqa: BLE001 - then the agent answers
            _LOGGER.exception("Local handling failed; passing the question on")
            return None

    async def _async_dispatch(self, user_input: ConversationInput) -> dict[str, Any]:
        """Ask the dispatcher which agent is on duty."""
        choice = await self._async_call(
            DISPATCH_SERVICE, {"intent_text": user_input.text, "wake_word": ""}, response=True
        )
        agent = (choice or {}).get("agent") or ""
        if agent == self.entity_id:
            _LOGGER.warning(
                "The dispatcher picked this agent itself. Exclude the assistant that "
                "uses it (input_text.ai_dispatcher_excluded_pipelines)"
            )
        elif agent and conversation.async_get_agent_info(self.hass, agent) is not None:
            return choice
        else:
            _LOGGER.warning("No usable agent from the dispatcher (%s)", choice)
        return {"agent": conversation.HOME_ASSISTANT_AGENT, "persona": "fallback"}

    async def _async_call(
        self, service: tuple[str, str], data: dict[str, Any], *, response: bool
    ) -> dict[str, Any] | None:
        """Call a pyscript service; a failure must never cost the answer."""
        try:
            async with asyncio.timeout(DISPATCH_TIMEOUT):
                return await self.hass.services.async_call(
                    *service, data, blocking=True, return_response=response
                )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("%s.%s failed: %s: %s", *service, type(err).__name__, err)
            return None

    def _fire(
        self,
        user_input: ConversationInput,
        result: ConversationResult,
        handled_by: str,
        choice: dict[str, Any],
    ) -> None:
        """Tell automations about the answer."""
        self.hass.bus.async_fire(
            EVENT_ANSWER,
            {
                "question": user_input.text,
                "answer": _speech(result),
                "error": result.response.response_type is intent.IntentResponseType.ERROR,
                "handled_by": handled_by,
                "agent": choice.get("agent") or conversation.HOME_ASSISTANT_AGENT,
                "persona": choice.get("persona") or "",
                "tts_engine": choice.get("tts_engine") or "",
                "tts_voice": choice.get("tts_voice") or "",
                "device_id": user_input.device_id,
                "satellite_id": getattr(user_input, "satellite_id", None),
                "conversation_id": result.conversation_id,
                "language": user_input.language,
            },
            context=user_input.context,
        )


def _speech(result: ConversationResult) -> str:
    """The text of an answer."""
    return (result.response.speech.get("plain", {}).get("speech") or "").strip()
