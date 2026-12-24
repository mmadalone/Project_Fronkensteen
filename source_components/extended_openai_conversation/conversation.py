"""Extended OpenAI Conversation agent entity."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal

from openai._exceptions import (
    APITimeoutError,
    BadRequestError,
    InternalServerError,
    NotFoundError,
    OpenAIError,
    RateLimitError,
)
from openai.types.chat.chat_completion import ChatCompletion, Choice
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
    Function as _ToolCallFunction,
)
import yaml

from homeassistant.components import conversation
from homeassistant.components.conversation import (
    ChatLog,
    ConversationEntity,
    ConversationEntityFeature,
    ConversationInput,
    ConversationResult,
    async_get_chat_log,
)
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import ATTR_NAME, MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    intent,
    template,
)
from homeassistant.helpers.chat_session import async_get_chat_session
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import ExtendedOpenAIConfigEntry
from .const import (
    CONTEXT_KEEP_OPENING,
    CONTEXT_TRIM_TARGET,
    CONF_ATTACH_USERNAME,
    CONF_CHAT_MODEL,
    CONF_FALLBACK_MODEL,
    CONF_CONTEXT_THRESHOLD,
    CONF_CONTEXT_TRUNCATE_STRATEGY,
    CONF_FUNCTIONS,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    CONF_MAX_TOKENS,
    CONF_PROMPT,
    CONF_REQUEST_TIMEOUT,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    CONF_USE_TOOLS,
    DEFAULT_ATTACH_USERNAME,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONF_FUNCTIONS,
    DEFAULT_FALLBACK_MODEL,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_CONTEXT_THRESHOLD,
    DEFAULT_CONTEXT_TRUNCATE_STRATEGY,
    DEFAULT_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    DEFAULT_MAX_TOKENS,
    DEFAULT_PROMPT,
    DEFAULT_TEMPERATURE,
    DEFAULT_TOP_P,
    DEFAULT_USE_TOOLS,
    DOMAIN,
    EVENT_CONVERSATION_FINISHED,
)
from .exceptions import (
    FunctionLoadFailed,
    FunctionNotFound,
    InvalidFunction,
    ParseArgumentsFailed,
    TokenLengthExceededError,
)
from .helpers import get_function_executor

_LOGGER = logging.getLogger(__name__)

# ── Gemini tool-call narration sanitizer ─────────────────────────────────
# Gemini 2.5 Flash returns text alongside function calls. When that text
# is raw call syntax (e.g. 'end_conversation()' or
# 'agent_interaction_log(agent_name="kramer", topic="goodbye")'),
# strip it so TTS doesn't speak function signatures aloud.
_TOOL_CALL_SYNTAX = re.compile(
    r'^[a-z_]+\([^)]*\)\.?$',
    re.IGNORECASE | re.DOTALL,
)
# Maverick leaks tool arguments without function name prefix:
# e.g. 'action="promote", library_id="foo")'
# Also catches unquoted (player=media_player.foo) and single-quoted values
_TOOL_ARG_VALUE = r'(?:"[^"]*"|\'[^\']*\'|[\w.:/_-]+)'
_ORPHAN_TOOL_ARGS = re.compile(
    r'\b[a-z_]+=\s*' + _TOOL_ARG_VALUE
    + r'(?:\s*,\s*[a-z_]+=\s*' + _TOOL_ARG_VALUE + r')*\s*\)?',
    re.IGNORECASE,
)
# Layer 4: Inline tool-param sequences embedded mid-sentence
# Catches residual (key="value", key2="value2") after earlier layers strip function names
_INLINE_TOOL_PARAMS = re.compile(
    r'\s*\(?[a-z_]+=\s*' + _TOOL_ARG_VALUE
    + r'(?:\s*,\s*[a-z_]+=\s*' + _TOOL_ARG_VALUE + r')*\s*\)?\s*',
    re.IGNORECASE,
)
# Layer 5: JSON tool-call objects embedded in response text
# Catches {"name": "web_search", "parameters": {"query": "..."}} patterns
# that some models emit instead of function-call syntax
_JSON_TOOL_OBJECT = re.compile(
    r'\{\s*"name"\s*:\s*"[a-z_][a-z0-9_]*"[^}]*(?:\{[^}]*\}[^}]*)?\}',
    re.IGNORECASE,
)

# eleven_v3 emotional tags, e.g. [whispers] [laughs] [mischievously].
# These are DELIBERATELY LEFT IN the spoken text -- the TTS renders them as
# delivery, not as words. This pattern strips them ONLY from the copy used for
# the continuation / farewell / echo-guard decisions below. NEVER apply it to
# the string handed to async_set_speech().
_SPEECH_TAG = re.compile(r'\[[^\[\]]{1,40}\]')


# Transient errors that warrant retrying with a fallback model
# How long a satellite's conversation history stays warm, in seconds.
# History is keyed by device rather than conversation_id (see
# _async_handle_message), so without an expiry a chat resumed the next
# morning would silently inherit last night's context. 30 minutes keeps a
# real conversation intact across long pauses while still starting clean
# once the user has plainly moved on.
HISTORY_TTL = 1800.0

_FALLBACK_ELIGIBLE_ERRORS = (APITimeoutError, RateLimitError, InternalServerError, NotFoundError)

# Models whose endpoint refuses reasoning control ("Reasoning is mandatory for this
# endpoint and cannot be disabled" -> HTTP 400). Learned at runtime, then skipped.
# Without this, the reasoning flag silently 400s a whole class of models.
_REASONING_LOCKED_MODELS: set[str] = set()


def _token_kwargs_for_model(model: str, max_tokens: int) -> dict:
    """Return the correct token parameter dict for the given model."""
    model_lower = model.lower()
    use_new_token_param = any(
        model_lower.startswith(prefix) or f"-{prefix}" in model_lower
        for prefix in ("gpt-4o", "gpt-5", "o1", "o3", "o4")
    )
    return {"max_completion_tokens": max_tokens} if use_new_token_param else {"max_tokens": max_tokens}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ExtendedOpenAIConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the OpenAI Conversation entities."""
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type != "conversation":
            continue

        async_add_entities(
            [ExtendedOpenAIAgentEntity(hass, config_entry, subentry)],
            config_subentry_id=subentry.subentry_id,
        )


class ExtendedOpenAIAgentEntity(
    ConversationEntity, conversation.AbstractConversationAgent
):
    """OpenAI conversation agent."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_supported_features = ConversationEntityFeature.CONTROL

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ExtendedOpenAIConfigEntry,
        subentry: ConfigSubentry,
    ) -> None:
        """Initialize the agent."""
        self.hass = hass
        self.entry = entry
        self.subentry = subentry
        # Keyed by SATELLITE (device_id), not conversation_id — see the note at
        # the hist_key assignment in _async_handle_message.
        self.history: dict[str, list[dict]] = {}
        # hist_key -> monotonic timestamp of the last turn, for HISTORY_TTL.
        self._history_ts: dict[str, float] = {}
        # Echo guard: conversation_id -> (normalised reply words, monotonic ts)
        self._last_reply: dict[str, tuple[list[str], float]] = {}

        self.options = subentry.data
        self._attr_unique_id = subentry.subentry_id

        model_display = self.options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
        fallback = self.options.get(CONF_FALLBACK_MODEL, DEFAULT_FALLBACK_MODEL)
        if fallback and fallback != model_display:
            model_display = f"{model_display} \u2192 {fallback}"
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="OpenAI",
            model=model_display,
            entry_type=dr.DeviceEntryType.SERVICE,
        )
        self.client = entry.runtime_data

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""
        return MATCH_ALL

    async def async_process(self, user_input: ConversationInput) -> ConversationResult:
        """Process a sentence."""
        with (
            async_get_chat_session(self.hass, user_input.conversation_id) as session,
            async_get_chat_log(self.hass, session, user_input) as chat_log,
        ):
            return await self._async_handle_message(user_input, chat_log)

    def _reasoning_extra_body(self, model: str) -> dict:
        """Build the OpenRouter `reasoning` override, if it applies.

        Gated on input_boolean.ai_eoc_disable_reasoning (user-config, not
        hardcoded) and skipped for models known to reject it.
        """
        if model in _REASONING_LOCKED_MODELS:
            return {}
        try:
            if "openrouter" not in str(self.client.base_url).lower():
                return {}
        except AttributeError:
            return {}
        try:
            st = self.hass.states.get("input_boolean.ai_eoc_disable_reasoning")
            if st is not None and st.state == "off":
                return {}
        except AttributeError:
            pass
        return {"reasoning": {"enabled": False}}

    def _echo_guard_cfg(self) -> tuple[bool, float, int, float]:
        """Read echo-guard tuning from helpers — user-config, not hardcoded.

        Mirrors the house convention (input_number.ai_tts_* for playback tuning).
        Falls back to safe defaults if a helper is missing so the component still
        works on a fresh install before helpers are merged.
        """
        def _num(entity_id: str, default: float) -> float:
            try:
                st = self.hass.states.get(entity_id)
                if st is not None and st.state not in ("unknown", "unavailable", ""):
                    return float(st.state)
            except (ValueError, TypeError, AttributeError):
                pass
            return default

        enabled = True
        try:
            st = self.hass.states.get("input_boolean.ai_echo_guard_enabled")
            if st is not None and st.state in ("on", "off"):
                enabled = st.state == "on"
        except AttributeError:
            pass
        return (
            enabled,
            _num("input_number.ai_echo_guard_overlap", 0.8),
            int(_num("input_number.ai_echo_guard_min_words", 5)),
            _num("input_number.ai_echo_guard_window_s", 60),
        )

    @staticmethod
    def _echo_words(text: str) -> list[str]:
        """Normalise to a word list for echo comparison.

        Accents are folded to ASCII (NFKD, then drop combining marks) BEFORE
        the [^a-z0-9 ] strip. Without the fold the strip shatters accented
        Spanish mid-word -- "a" + tilde + "no" became ["a", "o"] and
        "cumplea" + tilde + "nos" became ["cumplea", "os"] -- silently
        wrecking the overlap score in a Spanish-speaking household.
        """
        import re as _re
        import unicodedata as _ud
        _folded = _ud.normalize("NFKD", (text or "").lower())
        _folded = "".join(_c for _c in _folded if not _ud.combining(_c))
        return _re.sub(r"[^a-z0-9 ]+", " ", _folded).split()

    def _is_self_echo(self, conversation_id: str, text: str) -> bool:
        """True if `text` is the satellite mic re-hearing our own last reply.

        The Voice PE reopens its mic on continue_conversation while the TTS is
        still playing, so STT transcribes the agent's own speech as the next user
        turn. Captured live 2026-08-14:
            user turn 1: "Who am I talking to?"
            user turn 2: "McQuell, you're talking to Cosmo Kramer, your neigh..."
        A real follow-up is short and paraphrased; an echo is a long CONTIGUOUS
        run of our own words. Require >=5 words and an exact sub-sequence match
        within 60s to avoid blocking genuine replies.
        """
        import time as _time
        enabled, min_overlap, min_words, window_s = self._echo_guard_cfg()
        if not enabled:
            return False
        prev = self._last_reply.get(conversation_id)
        if not prev:
            return False
        prev_words, ts = prev
        if _time.monotonic() - ts > window_s:
            return False
        words = self._echo_words(text)
        if len(words) < min_words or not prev_words:
            return False
        # STT never transcribes TTS verbatim ("Miquel" came back as "McQuell"),
        # so exact sub-sequence matching would never fire. Use word overlap:
        # an echo reuses almost all of our vocabulary; a genuine follow-up does
        # not. Threshold and word floor come from helpers, not hardcoded here.
        uniq = set(words)
        overlap = len(uniq & set(prev_words)) / len(uniq)
        return overlap >= min_overlap

    async def _async_handle_message(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
    ) -> ConversationResult:
        """Call the API."""
        exposed_entities = self.get_exposed_entities()

        conversation_id = chat_log.conversation_id
        if self._is_self_echo(conversation_id, user_input.text):
            _LOGGER.warning(
                "Echo guard: dropped self-heard utterance %r (satellite mic "
                "transcribed our own TTS)", (user_input.text or "")[:80],
            )
            intent_response = intent.IntentResponse(language=user_input.language)
            intent_response.async_set_speech("")
            return conversation.ConversationResult(
                response=intent_response,
                conversation_id=conversation_id,
                continue_conversation=False,
            )

        # ── History key: the SATELLITE, not the conversation ─────────────────
        # HA mints a fresh conversation_id every time the mic is reopened with
        # assist_satellite.start_conversation, and the voice_handoff continuous
        # loop does exactly that on every turn. Keying history on it therefore
        # rebuilt `messages` from scratch on every single reply — the agent
        # remembered nothing said thirty seconds earlier, while appearing to
        # work. Measured 2026-08-20: total_tokens sat flat at ~15,150 across a
        # multi-turn conversation instead of climbing, and truncate_message_history
        # (threshold 32768) never fired because the total never grew.
        #
        # start_conversation exposes no conversation_id parameter, so the id
        # cannot be pinned from the caller side; the key has to come from
        # something else that is stable. device_id is the physical satellite, so
        # history now follows the room. self.history lives on the agent instance,
        # so it is already per-persona — this makes it per-persona-per-room.
        # Text/API callers have no device and fall back to conversation_id.
        hist_key = user_input.device_id or conversation_id

        # Expire stale history: resuming hours later should start clean rather
        # than silently dragging in last night's conversation.
        import time as _t
        _now = _t.monotonic()
        if hist_key in self.history and (
            _now - self._history_ts.get(hist_key, 0.0) > HISTORY_TTL
        ):
            _LOGGER.debug(
                "History for %s expired after %.0fs — starting fresh",
                hist_key, _now - self._history_ts.get(hist_key, 0.0),
            )
            self.history.pop(hist_key, None)
            self._history_ts.pop(hist_key, None)

        if hist_key in self.history:
            messages = self.history[hist_key]
            # ALWAYS regenerate messages[0]. The system prompt is not static —
            # it embeds live state: the exposed-entity dump, the time of day,
            # occupancy, budget. Reusing the stored copy freezes all of it at
            # whatever the house looked like when this history began.
            #
            # This bit hard on 2026-08-20. Keying history by device (above) made
            # histories long-lived, and the first message after a restart built
            # its system prompt while entities were still loading — leaving the
            # agent permanently holding a near-empty entity list (prompt_tokens
            # fell from ~15,150 to 1,367) and calling services on whatever junk
            # entity was still visible to it. The old per-turn conversation_id
            # rebuilt this every message, which hid the problem entirely.
            try:
                messages[0] = self._generate_system_message(
                    exposed_entities, user_input
                )
            except TemplateError as err:
                # Prefer a stale prompt over dropping the whole conversation.
                _LOGGER.error("Error re-rendering system prompt: %s", err)
            _LOGGER.debug(
                "History hit for %s: %d prior messages", hist_key, len(messages)
            )
        else:
            user_input.conversation_id = conversation_id
            try:
                system_message = self._generate_system_message(
                    exposed_entities, user_input
                )
            except TemplateError as err:
                _LOGGER.error("Error rendering prompt: %s", err)
                intent_response = intent.IntentResponse(language=user_input.language)
                intent_response.async_set_error(
                    intent.IntentResponseErrorCode.UNKNOWN,
                    f"Sorry, I had a problem with my template: {err}",
                )
                return conversation.ConversationResult(
                    response=intent_response, conversation_id=conversation_id
                )
            messages = [system_message]
        user_message = {"role": "user", "content": user_input.text}
        if self.options.get(CONF_ATTACH_USERNAME, DEFAULT_ATTACH_USERNAME):
            user = user_input.context.user_id
            if user is not None:
                user_message[ATTR_NAME] = user

        messages.append(user_message)

        msg_snapshot = len(messages)
        try:
            query_response = await self.query(user_input, messages, exposed_entities, 0)
        except _FALLBACK_ELIGIBLE_ERRORS as primary_err:
            fallback_model = self.options.get(CONF_FALLBACK_MODEL, DEFAULT_FALLBACK_MODEL)
            primary_model = self.options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
            if not fallback_model or fallback_model == primary_model:
                _LOGGER.error(
                    "Model %s failed: %s (no fallback configured)",
                    primary_model, primary_err,
                )
                intent_response = intent.IntentResponse(language=user_input.language)
                intent_response.async_set_error(
                    intent.IntentResponseErrorCode.UNKNOWN,
                    f"Sorry, I had a problem talking to OpenAI: {primary_err}",
                )
                return conversation.ConversationResult(
                    response=intent_response, conversation_id=conversation_id
                )
            _LOGGER.warning(
                "Model %s failed (%s: %s) — retrying with fallback model %s",
                primary_model, type(primary_err).__name__, primary_err, fallback_model,
            )
            del messages[msg_snapshot:]
            try:
                query_response = await self.query(
                    user_input, messages, exposed_entities, 0,
                    model_override=fallback_model,
                )
            except OpenAIError as fallback_err:
                _LOGGER.error(
                    "Fallback model %s also failed: %s",
                    fallback_model, fallback_err,
                )
                intent_response = intent.IntentResponse(language=user_input.language)
                intent_response.async_set_error(
                    intent.IntentResponseErrorCode.UNKNOWN,
                    f"Sorry, I had a problem talking to OpenAI: {primary_err}",
                )
                return conversation.ConversationResult(
                    response=intent_response, conversation_id=conversation_id
                )
        except OpenAIError as err:
            _LOGGER.error(err)
            intent_response = intent.IntentResponse(language=user_input.language)
            intent_response.async_set_error(
                intent.IntentResponseErrorCode.UNKNOWN,
                f"Sorry, I had a problem talking to OpenAI: {err}",
            )
            return conversation.ConversationResult(
                response=intent_response, conversation_id=conversation_id
            )
        except HomeAssistantError as err:
            _LOGGER.error(err, exc_info=err)
            intent_response = intent.IntentResponse(language=user_input.language)
            intent_response.async_set_error(
                intent.IntentResponseErrorCode.UNKNOWN,
                f"Something went wrong: {err}",
            )
            return conversation.ConversationResult(
                response=intent_response, conversation_id=conversation_id
            )

        msg = query_response.message.model_dump(exclude_none=True)
        if msg.get("tool_calls") == []:
            msg.pop("tool_calls", None)
        messages.append(msg)
        self.history[hist_key] = messages
        self._history_ts[hist_key] = _t.monotonic()

        self.hass.bus.async_fire(
            EVENT_CONVERSATION_FINISHED,
            {
                "response": query_response.response.model_dump(),
                "user_input": user_input,
                "messages": messages,
                "agent_id": self.subentry.subentry_id,
            },
        )

        # Sanitize once -- this exact string is what gets spoken, tags included.
        speech_text = self._sanitize_for_speech(query_response.message.content)

        intent_response = intent.IntentResponse(language=user_input.language)
        intent_response.async_set_speech(speech_text)

        # Detect if LLM is asking a follow-up question to enable continued
        # conversation. DECISION-ONLY copy with [tags] removed (2026-08-18): a
        # reply ending "...caos creativo? [whispers]" failed endswith("?")
        # below, so the mic never reopened. The English phrase list cannot
        # rescue a Spanish reply, where "?" is the only continuation signal.
        # _echo_words also counted "whispers" as a word the mic never heard.
        # speech_text above keeps every tag, in every position.
        response_text = re.sub(
            r'\s{2,}', ' ', _SPEECH_TAG.sub(' ', speech_text or '')
        ).strip()
        response_lower = response_text.lower()
        import time as _time_mod
        self._last_reply[conversation_id] = (
            self._echo_words(response_text), _time_mod.monotonic(),
        )

        is_farewell = any(
            phrase in response_lower
            for phrase in [
                "goodbye", "good bye", "bye", "farewell", "see you",
                "take care", "catch you later", "later,", "goodnight",
                "good night", "until next time", "signing off",
                "adios", "adiós", "hasta luego", "hasta la vista",
            ]
        )

        should_continue = not is_farewell and (
            response_text.rstrip().endswith("?") or any(
                phrase in response_lower
                for phrase in [
                    "which one",
                    "would you like",
                    "do you want",
                    "would you prefer",
                    "which do you",
                    "what would you",
                    "shall i",
                    "should i",
                    "choose from",
                    "select from",
                    "pick from",
                ]
            )
        )

        # NOTE (2026-08-14): continue_conversation was briefly forced OFF here after
        # the satellite mic transcribed the agent's own TTS as the next user turn.
        # Root causes have since been fixed: reasoning tokens disabled (replies are
        # now ~35 tokens instead of truncating at 1500) and finished_speaking_detection
        # moved relaxed -> aggressive. Re-enabled deliberately: the user wants the mic
        # to reopen when a persona asks a question.
        # If self-hearing returns, do NOT just disable this again -- the fix is either
        # lower speaker volume (AEC headroom) or an echo guard comparing the incoming
        # utterance against the previous response for the same conversation_id.

        return conversation.ConversationResult(
            response=intent_response,
            conversation_id=conversation_id,
            continue_conversation=should_continue,
        )

    def _generate_system_message(
        self, exposed_entities, user_input: conversation.ConversationInput
    ):
        raw_prompt = self.options.get(CONF_PROMPT, DEFAULT_PROMPT)
        prompt = self._async_generate_prompt(raw_prompt, exposed_entities, user_input)
        return {"role": "system", "content": prompt}

    def _async_generate_prompt(
        self,
        raw_prompt: str,
        exposed_entities,
        user_input: conversation.ConversationInput,
    ) -> str:
        """Generate a prompt for the user."""
        return template.Template(raw_prompt, self.hass).async_render(
            {
                "ha_name": self.hass.config.location_name,
                "exposed_entities": exposed_entities,
                "current_device_id": user_input.device_id,
            },
            parse_result=False,
        )

    def get_exposed_entities(self):
        states = [
            state
            for state in self.hass.states.async_all()
            if async_should_expose(self.hass, conversation.DOMAIN, state.entity_id)
        ]
        entity_registry = er.async_get(self.hass)
        exposed_entities = []
        for state in states:
            entity_id = state.entity_id
            entity = entity_registry.async_get(entity_id)

            aliases = []
            if entity and entity.aliases:
                # Newer HA versions put a marker in this list that stands for
                # the entity's own name (ComputedNameType). It isn't text.
                aliases = [a for a in entity.aliases if isinstance(a, str)]

            exposed_entities.append(
                {
                    "entity_id": entity_id,
                    "name": state.name,
                    "state": self.hass.states.get(entity_id).state,
                    "aliases": aliases,
                }
            )
        return exposed_entities

    def _bridge_content_tool_calls(self, text: str) -> list | None:
        """Parse JSON tool objects from content into synthetic tool_calls.

        Some models (notably Llama 4 Maverick on OpenRouter) emit function
        calls as ``{"name": "func", "parameters": {...}}`` JSON blobs inside
        message.content instead of using the OpenAI tool_calls API field.
        Returns a list of ChatCompletionMessageToolCall ready for
        execute_tool_calls() — or None if nothing valid was found.

        Validates each candidate against the registered function specs so we
        never invent a call to a function that wasn't exposed to the model.
        Tolerates `parameters`, `arguments`, and `args` as the kwargs key,
        and accepts either dict or JSON-string params.
        """
        if not text:
            return None
        valid_names = {s["spec"]["name"] for s in self.get_functions()}
        if not valid_names:
            return None
        bridged = []
        for m in _JSON_TOOL_OBJECT.finditer(text):
            try:
                obj = json.loads(m.group(0))
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            name = obj.get("name") or obj.get("function") or obj.get("tool")
            if not name or name not in valid_names:
                continue
            params = obj.get("parameters")
            if params is None:
                params = obj.get("arguments")
            if params is None:
                params = obj.get("args", {})
            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except (json.JSONDecodeError, ValueError):
                    params = {}
            if not isinstance(params, dict):
                params = {}
            try:
                bridged.append(
                    ChatCompletionMessageToolCall(
                        id=f"bridge_{len(bridged)}_{name}",
                        type="function",
                        function=_ToolCallFunction(
                            name=name,
                            arguments=json.dumps(params),
                        ),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning(
                    "EOC bridge: failed to synthesize tool_call for %s: %s",
                    name, exc,
                )
        return bridged or None

    def _sanitize_for_speech(self, text: str | None) -> str | None:
        """Strip raw tool-call syntax leaked into message.content.

        Layer 1: Entire response is a bare function call → return None.
        Layer 2: Response contains known function names → strip them.
        Layer 3: Orphaned keyword arguments (Maverick pattern) → strip
                 key="value" sequences that look like tool parameters.
        Layer 4: Inline tool-param sequences (mid-sentence leaks) → strip
                 residual key="value" pairs left by earlier layers.
        Layer 5: JSON tool-call objects → strip {"name": "...", "parameters": {...}}
                 patterns emitted by some models instead of function-call syntax.
        Layer 6: Pseudo-tool-call detection (AP-82) → strip [known_function_name]
                 patterns emitted as text instead of real tool_calls. Logs a
                 WARNING when detected so prompt issues can be surfaced.
        Layer 7: ElevenLabs [stage directions] → strip all [tags] when TTS test
                 mode is on (HA Cloud reads them literally).

        Layers 2–6 cascade: each cleans progressively so Layer 2 stripping a
        function name exposes orphaned args for Layer 3, and any remaining
        inline params are caught by Layers 4–6.
        """
        if not text:
            return text
        cleaned = text.strip()
        # Layer 1: Entire response is a bare function call
        if _TOOL_CALL_SYNTAX.match(cleaned):
            return None
        # Layer 2: Build pattern from configured function names
        try:
            funcs = self.get_functions() or []
            names = [s["spec"]["name"] for s in funcs if "spec" in s]
        except Exception:
            names = []
        if names:
            pattern = re.compile(
                r'\b(?:' + '|'.join(re.escape(n) for n in names) + r')\s*\(',
                re.IGNORECASE,
            )
            if pattern.search(cleaned):
                cleaned = pattern.sub('', cleaned)
                cleaned = re.sub(r'\([^)]*\)', '', cleaned)
                cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
                cleaned = re.sub(r'^[,;.\s]+', '', cleaned).strip()
        # Layer 3: Orphaned tool arguments without function name
        # Maverick leaks: action="promote", library_id="foo")
        if _ORPHAN_TOOL_ARGS.search(cleaned):
            cleaned = _ORPHAN_TOOL_ARGS.sub('', cleaned)
            cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
            cleaned = re.sub(r'[,;.\s]+$', '', cleaned).strip()
            cleaned = re.sub(r'^[,;.\s]+', '', cleaned).strip()
        # Layer 4: Inline tool-param sequences (mid-sentence leaks)
        # Catches residual (key="value", ...) after earlier layers strip function names
        if _INLINE_TOOL_PARAMS.search(cleaned):
            cleaned = _INLINE_TOOL_PARAMS.sub(' ', cleaned)
            cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
            cleaned = re.sub(r'[,;.\s]+$', '', cleaned).strip()
            cleaned = re.sub(r'^[,;.\s]+', '', cleaned).strip()
        # Layer 5: JSON tool-call objects (e.g. {"name": "func", "parameters": {...}})
        if _JSON_TOOL_OBJECT.search(cleaned):
            cleaned = _JSON_TOOL_OBJECT.sub('', cleaned)
            cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
            cleaned = re.sub(r'[,;.\s]+$', '', cleaned).strip()
            cleaned = re.sub(r'^[,;.\s]+', '', cleaned).strip()
        # Layer 6: Detect [known_function_name] pseudo-tool-calls (AP-82 LLM
        # tool pretense). Some models (Llama 4 Maverick observed 2026-04-11)
        # write the function name in brackets instead of emitting a real
        # tool_call, then add a fake "done" confirmation. This layer strips
        # the pseudo-calls from speech AND logs a WARNING so we can detect
        # and fix prompt/tool-description issues. Scoped to known function
        # names only — legitimate ElevenLabs tags like [sighs], [chuckles]
        # are preserved (those are handled by Layer 7 in test mode).
        if names:
            pseudo_pattern = re.compile(
                r'\[(' + '|'.join(re.escape(n) for n in names) + r')(?:\([^\]]*\))?\]',
                re.IGNORECASE,
            )
            pseudo_matches = pseudo_pattern.findall(cleaned)
            if pseudo_matches:
                for fn_name in pseudo_matches:
                    _LOGGER.warning(
                        "EOC tool-pretense detected (AP-82): LLM wrote "
                        "[%s] as text instead of emitting a real function "
                        "call. Agent may be faking confirmations without "
                        "actually calling the tool. Check prompt tool-call "
                        "directives.", fn_name,
                    )
                cleaned = pseudo_pattern.sub('', cleaned)
                cleaned = re.sub(r'\s{2,}', ' ', cleaned).strip()
                cleaned = re.sub(r'[,;.\s]+$', '', cleaned).strip()
                cleaned = re.sub(r'^[,;.\s]+', '', cleaned).strip()
        # Layer 7: Strip ElevenLabs [stage directions] when TTS test mode
        # routes to HA Cloud (which reads them literally).
        try:
            if self.hass.states.get("input_boolean.ai_tts_test_mode").state == "on":
                cleaned = re.sub(r'\[.*?\]', '', cleaned).strip()
        except Exception:
            pass
        return cleaned or None

    def get_functions(self):
        try:
            function = self.options.get(CONF_FUNCTIONS)
            result = yaml.safe_load(function) if function else DEFAULT_CONF_FUNCTIONS
            if result:
                for setting in result:
                    function_executor = get_function_executor(
                        setting["function"]["type"]
                    )
                    setting["function"] = function_executor.to_arguments(
                        setting["function"]
                    )
            return result
        except (InvalidFunction, FunctionNotFound) as e:
            raise e
        except:
            raise FunctionLoadFailed()

    async def truncate_message_history(
        self, messages, exposed_entities, user_input: conversation.ConversationInput
    ):
        """Truncate message history."""
        strategy = self.options.get(
            CONF_CONTEXT_TRUNCATE_STRATEGY, DEFAULT_CONTEXT_TRUNCATE_STRATEGY
        )

        if strategy == "bookend":
            # Drop from the MIDDLE, never from the start.
            #
            # Trimming oldest-first is the obvious move and the wrong one here:
            # the opening exchange is what the conversation is ABOUT. For a
            # therapist persona that is the presenting problem — the one thing
            # that must survive however old it gets. Recent turns matter too,
            # because that is where the thread currently is. What nobody misses
            # is the middle.
            #
            # Deliberately NOT summarisation: that would put a second LLM
            # round-trip in the middle of a reply — seconds of dead air on a
            # voice path — and would paraphrase away the exact wording a
            # therapist should be able to quote back at you.
            keep_open = CONTEXT_KEEP_OPENING
            body = messages[1:]                 # messages[0] is the system prompt
            if len(body) <= keep_open + 2:
                return                          # nothing worth dropping yet

            target = max(2, int(len(body) * CONTEXT_TRIM_TARGET))
            opening, recent = body[:keep_open], body[-target:]

            # Never separate a tool result from the assistant message that
            # requested it — the API rejects an orphaned tool message.
            while recent and recent[0].get("role") == "tool":
                recent = recent[1:]

            dropped = len(body) - len(opening) - len(recent)
            if dropped <= 0:
                return

            messages[1:] = opening + [{
                "role": "system",
                "content": (
                    f"[{dropped} earlier messages from this same conversation were "
                    "dropped to save room. The opening above and the recent messages "
                    "below are intact. If you need something from the missing "
                    "stretch, ask rather than invent it.]"
                ),
            }] + recent
            _LOGGER.info(
                "Trimmed %d middle messages (kept %d opening + %d recent)",
                dropped, len(opening), len(recent),
            )
            return

        if strategy == "clear":
            last_user_message_index = None
            for i in reversed(range(len(messages))):
                if messages[i]["role"] == "user":
                    last_user_message_index = i
                    break

            if last_user_message_index is not None:
                del messages[1:last_user_message_index]
                # refresh system prompt when all messages are deleted
                messages[0] = self._generate_system_message(
                    exposed_entities, user_input
                )

    async def query(
        self,
        user_input: conversation.ConversationInput,
        messages,
        exposed_entities,
        n_requests,
        model_override: str | None = None,
    ) -> OpenAIQueryResponse:
        """Process a sentence."""
        model = model_override or self.options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
        max_tokens = self.options.get(CONF_MAX_TOKENS, DEFAULT_MAX_TOKENS)
        top_p = self.options.get(CONF_TOP_P, DEFAULT_TOP_P)
        temperature = self.options.get(CONF_TEMPERATURE, DEFAULT_TEMPERATURE)
        request_timeout = self.options.get(CONF_REQUEST_TIMEOUT, DEFAULT_REQUEST_TIMEOUT)
        use_tools = self.options.get(CONF_USE_TOOLS, DEFAULT_USE_TOOLS)
        context_threshold = self.options.get(
            CONF_CONTEXT_THRESHOLD, DEFAULT_CONTEXT_THRESHOLD
        )
        functions = list(map(lambda s: s["spec"], self.get_functions()))
        function_call = "auto"
        if n_requests == self.options.get(
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
            DEFAULT_MAX_FUNCTION_CALLS_PER_CONVERSATION,
        ):
            function_call = "none"

        tool_kwargs = {"functions": functions, "function_call": function_call}
        if use_tools:
            tool_kwargs = {
                "tools": [{"type": "function", "function": func} for func in functions],
                "tool_choice": function_call,
            }

        if len(functions) == 0:
            tool_kwargs = {}

        _LOGGER.info("Prompt for %s: %s", model, json.dumps(messages))

        token_kwargs = _token_kwargs_for_model(model, max_tokens)

        # PATCH: OpenRouter free-tier models are reasoning models. Reasoning tokens
        # count against max_tokens -> finish_reason="length" truncation (the persona
        # speaks "token length exceeded") and 20s+ latency. Measured on
        # nvidia/nemotron-3-super-120b-a12b:free -- 96 completion tokens baseline vs
        # 33 with reasoning disabled. effort=low is WORSE (135); exclude=true hides
        # reasoning but still consumes it (105). Only applied to OpenRouter.
        extra_body = self._reasoning_extra_body(model)

        create_kwargs = dict(
            model=model,
            messages=messages,
            top_p=top_p,
            temperature=temperature,
            user=user_input.conversation_id,
            timeout=float(request_timeout),
            **token_kwargs,
            **tool_kwargs,
        )
        try:
            response = await self.client.chat.completions.create(
                extra_body=extra_body, **create_kwargs
            )
        except BadRequestError as err:
            # Some endpoints mandate reasoning and 400 the flag. Remember and retry
            # clean, so one provider quirk can't disqualify a model entirely.
            if not extra_body or "reasoning" not in str(err).lower():
                raise
            _LOGGER.warning(
                "Model %s rejects reasoning control (%s) — retrying without it "
                "and disabling the flag for this model", model, str(err)[:120],
            )
            _REASONING_LOCKED_MODELS.add(model)
            response = await self.client.chat.completions.create(**create_kwargs)

        _LOGGER.info("Response %s", json.dumps(response.model_dump(exclude_none=True)))

        if response.usage and response.usage.total_tokens > context_threshold:
            await self.truncate_message_history(messages, exposed_entities, user_input)

        choice: Choice = response.choices[0]
        message = choice.message

        if choice.finish_reason == "function_call" or (
            choice.finish_reason == "stop" and choice.message.function_call is not None
        ):
            return await self.execute_function_call(
                user_input, messages, message, exposed_entities, n_requests + 1,
                model_override=model_override,
            )
        # Bridge: some models (Llama 4 Maverick on OpenRouter, etc.) emit
        # function calls as JSON inside message.content rather than via the
        # tool_calls API field. Without this bridge, EOC sees no tool_calls,
        # treats the JSON as plain speech, the L5 sanitizer strips it, and
        # the user hears the natural-language preamble while the function
        # never dispatches. Detect those JSON objects, validate against
        # registered function specs, and synthesize tool_calls so
        # execute_tool_calls() can dispatch them normally.
        if (
            not message.tool_calls
            and message.content
            and choice.finish_reason in ("stop", "tool_calls")
            and _JSON_TOOL_OBJECT.search(message.content)
        ):
            bridged = self._bridge_content_tool_calls(message.content)
            if bridged:
                cleaned = _JSON_TOOL_OBJECT.sub('', message.content)
                cleaned = re.sub(r'\s+', ' ', cleaned).strip() or None
                message = message.model_copy(
                    update={"content": cleaned, "tool_calls": bridged}
                )
                _LOGGER.info(
                    "EOC bridge: synthesized %d tool_calls from message.content "
                    "(model=%s)", len(bridged), model
                )
                return await self.execute_tool_calls(
                    user_input, messages, message, exposed_entities, n_requests + 1,
                    model_override=model_override,
                )
        # Some OpenAI servers returns tool_calls=[] on normal "stop" completions.
        # Only enter tool execution when tool_calls is present AND non-empty.
        if message.tool_calls and (
            choice.finish_reason == "tool_calls" or choice.finish_reason == "stop"
        ):
            return await self.execute_tool_calls(
                user_input, messages, message, exposed_entities, n_requests + 1,
                model_override=model_override,
            )
        if choice.finish_reason == "length":
            raise TokenLengthExceededError(response.usage.completion_tokens)

        return OpenAIQueryResponse(response=response, message=message)

    async def execute_function_call(
        self,
        user_input: conversation.ConversationInput,
        messages,
        message: ChatCompletionMessage,
        exposed_entities,
        n_requests,
        model_override: str | None = None,
    ) -> OpenAIQueryResponse:
        function_name = message.function_call.name
        function = next(
            (s for s in self.get_functions() if s["spec"]["name"] == function_name),
            None,
        )
        if function is not None:
            return await self.execute_function(
                user_input,
                messages,
                message,
                exposed_entities,
                n_requests,
                function,
                model_override=model_override,
            )
        raise FunctionNotFound(function_name)

    async def execute_function(
        self,
        user_input: conversation.ConversationInput,
        messages,
        message: ChatCompletionMessage,
        exposed_entities,
        n_requests,
        functionSpec,
        model_override: str | None = None,
    ) -> OpenAIQueryResponse:
        function = functionSpec["function"]
        function_executor = get_function_executor(function["type"])

        try:
            arguments = json.loads(message.function_call.arguments)
        except json.decoder.JSONDecodeError as err:
            raise ParseArgumentsFailed(message.function_call.arguments) from err

        if self.should_run_in_background(arguments):
            # create a delayed function and execute in background
            function_executor = get_function_executor("composite")
            self.entry.async_create_task(
                self.hass,
                function_executor.execute(
                    self.hass,
                    self.get_delayed_function(function, arguments),
                    arguments,
                    user_input,
                    exposed_entities,
                ),
            )
            result = "Scheduled"
        else:
            result = await function_executor.execute(
                self.hass, function, arguments, user_input, exposed_entities
            )

        messages.append(
            {
                "role": "function",
                "name": message.function_call.name,
                "content": str(result),
            }
        )
        return await self.query(user_input, messages, exposed_entities, n_requests, model_override=model_override)

    async def execute_tool_calls(
        self,
        user_input: conversation.ConversationInput,
        messages,
        message: ChatCompletionMessage,
        exposed_entities,
        n_requests,
        model_override: str | None = None,
    ) -> OpenAIQueryResponse:
        messages.append(message.model_dump(exclude_none=True))
        for tool in message.tool_calls:
            function_name = tool.function.name
            function = next(
                (s for s in self.get_functions() if s["spec"]["name"] == function_name),
                None,
            )
            if function is not None:
                result = await self.execute_tool_function(
                    user_input,
                    tool,
                    exposed_entities,
                    function,
                )

                messages.append(
                    {
                        "tool_call_id": tool.id,
                        "role": "tool",
                        "name": function_name,
                        "content": str(result),
                    }
                )
            else:
                raise FunctionNotFound(function_name)
        return await self.query(user_input, messages, exposed_entities, n_requests, model_override=model_override)

    async def execute_tool_function(
        self,
        user_input: conversation.ConversationInput,
        tool,
        exposed_entities,
        functionSpec,
    ) -> Any:
        function = functionSpec["function"]
        function_executor = get_function_executor(function["type"])

        try:
            arguments = json.loads(tool.function.arguments)
        except json.decoder.JSONDecodeError as err:
            raise ParseArgumentsFailed(tool.function.arguments) from err

        if self.should_run_in_background(arguments):
            # create a delayed function and execute in background
            function_executor = get_function_executor("composite")
            self.entry.async_create_task(
                self.hass,
                function_executor.execute(
                    self.hass,
                    self.get_delayed_function(function, arguments),
                    arguments,
                    user_input,
                    exposed_entities,
                ),
            )
            result = "Scheduled"
        else:
            result = await function_executor.execute(
                self.hass, function, arguments, user_input, exposed_entities
            )
        return result

    def should_run_in_background(self, arguments) -> bool:
        """Check if function needs delay."""
        return isinstance(arguments, dict) and arguments.get("delay") is not None

    def get_delayed_function(self, function, arguments) -> dict:
        """Execute function with delay."""
        # create a composite function with delay in script function
        return {
            "type": "composite",
            "sequence": [
                {
                    "type": "script",
                    "sequence": [{"delay": arguments["delay"]}],
                },
                function,
            ],
        }


class OpenAIQueryResponse:
    """OpenAI query response value object."""

    def __init__(
        self, response: ChatCompletion, message: ChatCompletionMessage
    ) -> None:
        """Initialize OpenAI query response value object."""
        self.response = response
        self.message = message
