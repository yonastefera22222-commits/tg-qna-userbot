"""FSM state definitions for the Dashboard Bot."""

from aiogram.fsm.state import State, StatesGroup


class WizardStates(StatesGroup):
    waiting_api_id = State()
    waiting_api_hash = State()
    waiting_phone = State()
    waiting_otp = State()
    waiting_login_email = State()
    waiting_login_email_code = State()
    #: Owner asked for the *login* code by email (not the setup verification).
    #: The switch happens inside a Telegram login, so this is reached only with a
    #: live attempt - from the code screen, which is where the keypad always is.
    waiting_email_login_address = State()
    waiting_email_login_code = State()
    waiting_qr_2fa = State()
    waiting_2fa = State()
    waiting_string_session = State()
    waiting_ai_key = State()
    waiting_custom_model = State()


class GroupStates(StatesGroup):
    waiting_search_query = State()
    waiting_trigger_keywords = State()
    #: Owner is typing the words that fire the "first comment" race for one
    #: group. Separate states per race because the two lists are stored, shown
    #: and cleared independently - one state plus a "which race" slot would
    #: have to survive the answer arriving with no callback attached.
    waiting_first_comment_triggers = State()
    waiting_screenshot_triggers = State()
    #: Owner is sending the picture to store for one group. The chat id and the
    #: screen to return to live in the FSM data, because the photo arrives with
    #: no callback attached to carry them.
    waiting_screenshot = State()


class ExnessStates(StatesGroup):
    """One state per Exness credential field.

    Separate states rather than one plus a "which field" slot: the answer text
    is validated differently per field (a Gateway URL must parse, an account ID
    must be digits), and a wrong guess at this point means the owner's next
    price question is answered "no live data" with no clue why.
    """

    waiting_api_key = State()
    waiting_private_key = State()
    waiting_account_id = State()
    waiting_gateway_url = State()


class DashboardStates(StatesGroup):
    waiting_sim_question = State()
    waiting_ai_key_update = State()
    waiting_custom_model_update = State()
    #: Channel Q&A Mode prompts. The two halves are collected separately
    #: because the source may be a username/link/channel id while the
    #: destination must be a personal-account username.
    waiting_channel_source = State()
    waiting_channel_destination = State()


def _state_names(group: type[StatesGroup]) -> tuple[str, ...]:
    """Fully-qualified state strings, e.g. ``DashboardStates:waiting_ai_key_update``."""
    return tuple(f"{group.__name__}:{name}" for name in group.__dict__ if not name.startswith("_"))


#: States owned by the AI / model menus (ai_settings router). The wizard's
#: catch-all must not consume input that belongs to them.
AI_MENU_STATES = frozenset(
    {
        f"{DashboardStates.__name__}:waiting_ai_key_update",
        f"{DashboardStates.__name__}:waiting_custom_model_update",
        *_state_names(ExnessStates),
    }
)

#: States whose input arrives as media rather than text. The wizard's catch-all
#: answers *text*, so without this a photo sent to the screenshot step would be
#: met with "I am waiting for a different kind of input" instead of being stored.
MEDIA_MENU_STATES = frozenset(_state_names(GroupStates))
