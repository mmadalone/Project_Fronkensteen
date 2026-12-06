![Voice Calendar Event](https://raw.githubusercontent.com/mmadalone/Project_Fronkensteen/main/images/header/voice_calendar_event-header.jpeg)

# Voice — Calendar Event (unified)

Full CRUD for Google Calendar events via voice. Create, find, delete, and edit events through the agent tool system.

## How It Works

```
┌──────────────────────────────────────────┐
│  Agent tool: calendar_event              │
│  LLM picks operation + parses fields     │
└──────────────┬───────────────────────────┘
               │
┌──────────────▼───────────────────────────┐
│  Blueprint: voice_calendar_event.yaml    │
│  Dispatches by operation (choose block)  │
└──────────────┬───────────────────────────┘
               │
  ┌────────────┼────────────┬──────────────┐
  ▼            ▼            ▼              ▼
CREATE       FIND        DELETE          EDIT
pyscript.    pyscript.   pyscript.      pyscript.
calendar_    calendar_   calendar_      calendar_
create_      find_       delete_        edit_
event        events      event          event
  │            │            │              │
  │            │       calendar_utils  save the new copy
  │         calendar_  delete_event_   first (calendar.
  │         utils.     by_uid (+ the   create_event, read
  │         get_events occurrence's    back), then remove
  │                    recurrence_id)  the original
  └────────────┼────────────┴──────────────┘
               │
┌──────────────▼───────────────────────────┐
│  Common: Memory + Whisper + TTS confirm  │
│  (per-operation prompts, skip for find)  │
└──────────────────────────────────────────┘
```

## Operations

| Operation | User says | What happens |
|-----------|-----------|-------------|
| **create** | "Add dentist tomorrow at 2pm" | Validates, creates the event, reads the day back to confirm it is there, refreshes L2/L1. Returns the new event's `uid` |
| **find** | "What's on my calendar Friday?", "anything this weekend?" | The title is optional: with no title it lists everything on the day (`start_date`) or in the range (`end_date_time` = last day). Returns events with `uid` (plus `recurrence_id` for one occurrence of a repeating event). Titles that only partly match (another word form, a different name, part of a word) are listed apart in `partial_matches` |
| **delete** | "Delete my dentist appointment" | Finds by title + date (or a `uid` from a find) and deletes exactly that event; one occurrence of a repeating event is deleted by its `recurrence_id` |
| **edit** | "Move my meeting to 3pm", "add 'bring snacks' to the notes" | Saves the updated copy first and checks it is on the calendar, then removes the original (only that occurrence of a repeating event). Returns the copy's new `uid`. `add_to_description` appends to the notes |

## Safety Rules

Voice delete/edit act on an event only when there is no doubt which one is meant; otherwise they answer with the candidates and the agent asks the user.

- **One occurrence stays one occurrence.** Every occurrence of a repeating event shares one uid, and a uid-only delete removes the whole series on Google, so one-occurrence deletes and edits always send the occurrence's `recurrence_id`. A repeating event that comes back without one is refused (unless the whole series was asked for).
- **Edits never lose the event.** The new copy is saved and read back first; the original is removed only once the copy is there. If the calendar is unreachable (an unavailable calendar entity drops a create without an error), nothing is removed.
- **Titles must match as words.** Acting directly needs the words said to be in the title as whole words. Another form of a word (a plural, `-ing`, a different name such as Daniel / Daniela, a prefix), a match inside a longer word (`spa` / `Spanish class`) or the same words in another order is offered for confirmation instead. A route written `Madrid-Valencia` is not the `Valencia-Madrid` trip.
- **A uid is checked against what was said.** A uid left over from an earlier turn, or picked from the wrong row, is refused when its title or date doesn't fit the request, or when another event fits better.
- **Notes are never removed by voice.** `new_description` must keep the current text; `add_to_description` adds to it. Rewording or removing notes is done in the calendar app.
- **After a delete, the calendar is read again**, and the answer says so if anything other than what was asked disappeared or stayed.

## Recurring Event Support

| Scope | Effect | Example |
|-------|--------|---------|
| `this_instance` (default) | Delete/edit only this occurrence | "Delete my yoga class next Tuesday" |
| `this_and_future` | Delete this + all future | "Cancel all future yoga classes" |
| `entire_series` | Delete the entire recurring series | "Delete all my yoga classes" |

An occurrence renamed in the calendar app keeps the series' own title for whole-series and from-here-on deletes: the user names the series by its title, or the agent asks first.

## Limitations

- **Edit propagation**: Only single-instance edit supported. Series/future editing not available (Google Calendar lacks UPDATE_EVENT)
- **Recurring creation**: Cannot create recurring events via voice (no `rrule` in `calendar.create_event`)
- **Edit = new copy + delete**: the event gets a new uid (returned); guests, reminders and video-call links are not copied, and an edited occurrence becomes a separate event (a later whole-series delete leaves it)
- **Notes**: voice can add to an event's description but not reword or remove it
- **Fields can't be cleared by voice** (e.g. removing a location)

## Dependencies

| Component | Purpose |
|-----------|---------|
| HACS `calendar_utils` | UID retrieval (`get_events`) + delete (`delete_event_by_uid`). Its `get_events` must return `recurrence_id` and `rrule` (`LIST_EVENT_FIELDS` in `const.py`); without them voice delete/edit refuse everything except an explicit whole-series delete, to protect repeating events |
| `calendar.create_event` | HA Core — create + recreate-after-edit |
| `pyscript/calendar_promote.py` | All 4 pyscript services + L2/L1 refresh |

## Blueprint Inputs

| Section | Input | Default |
|---------|-------|---------|
| **Defaults** | `default_calendar` | *(required)* |
| | `default_duration_minutes` | 60 |
| **TTS** | `enable_confirmation_tts` | true |
| | `confirmation_prompt_create` | *(brief confirm)* |
| | `confirmation_prompt_delete` | *(brief confirm)* |
| | `confirmation_prompt_edit` | *(brief confirm)* |
| | `conversation_agent` | "" |
| | `use_dispatcher` | true |
| | `tts_speaker` | "" |
| **Memory** | `enable_memory` | true |
| | `enable_whisper` | true |
| **Infra** | `post_tts_delay` | 3 |

## Agent Tool Availability

| Variant | Available |
|---------|-----------|
| Standard | Yes (all 5 personas) |
| Bedtime | Yes (all 5 personas) |
