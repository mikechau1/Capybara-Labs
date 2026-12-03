"""Login and the identity sent to the API. Card M1-07 owns this file."""

import streamlit as st

from components.login_screen import render_login_screen
from core import config

# The API's error code for an expired access token (api/app/modules/auth/dependencies.py).
TOKEN_EXPIRED = "token_expired"

# Shipped in .streamlit/secrets.toml.example. Anyone who knows it can forge a login cookie.
PLACEHOLDER_COOKIE_SECRET = "replace-with-a-long-random-string"

# Keep in step with api/app/modules/auth/dev_users.py.
DEV_USERNAMES = [
    "eng.member",
    "eng.manager",
    "eng.owner",
    "fin.member",
    "fin.manager",
    "fin.owner",
    "app.admin",
]


def ensure_logged_in() -> None:
    """Stop the page until someone is logged in."""
    if config.AUTH_MODE == "dev":
        st.sidebar.selectbox(
            "Dev login (AUTH_MODE=dev)",
            DEV_USERNAMES,
            key="dev_user",
            on_change=_forget_previous_user,
        )
        return
    if _cookie_secret_is_placeholder():
        st.error(
            "Login is turned off: `cookie_secret` in `ui/.streamlit/secrets.toml` is still the "
            "example value, so anyone could forge a login cookie. Set it to a random value "
            "(the file says how), then restart the ui service."
        )
        st.stop()
    if not st.user.is_logged_in:
        render_login_screen(
            heading="Ask the whole company.",
            text="Answers come from Engineering and Finance docs, tickets and Discord threads, "
            "using only the parts you're allowed to read.",
            button_label="Log in with your company account",
            on_click=st.login,
        )
        st.stop()


# What the chat page keeps for the user on screen (views/chat.py, components/conversation_list.py,
# components/quick_questions.py).
_PER_USER_STATE = (
    "conversation_id",
    "chat_turns",
    "conversation_notice",
    "pending_question",
    "quick_notice",
)


def _forget_previous_user() -> None:
    """Dev login switched: the page starts clean for the new user. Otherwise the previous user's
    open conversation is missing from the new user's list, and the page would say it was closed
    because their access changed."""
    for key in _PER_USER_STATE:
        st.session_state.pop(key, None)


def _cookie_secret_is_placeholder() -> bool:
    try:
        secret = st.secrets["auth"]["cookie_secret"]
    except (KeyError, FileNotFoundError):
        return False  # no [auth] settings: st.login reports that itself
    return secret == PLACEHOLDER_COOKIE_SECRET


def ask_to_log_in_again() -> None:
    """Stop the page because the saved access token has expired.

    Streamlit saves the access token at login and never refreshes it, so once it expires
    (30 minutes, set in the Keycloak realm) the fix is a fresh login. Keycloak's own session
    idles out after the same 30 minutes, so this usually means typing the password again.
    """
    render_login_screen(
        heading="Your session has expired.",
        text="Sessions last 30 minutes. Log in again to continue.",
        button_label="Log in again",
        on_click=st.login,
    )
    st.stop()


def show_rejected_login(detail: str) -> None:
    """Stop the page because the API refused the token for a reason other than expiry.

    Logging in again would fetch a token the API refuses the same way, so this shows the
    API's reason instead of a login button that loops. Logging out still clears the cookie.
    """
    st.error(
        f"{detail} If it happens again after logging out and back in, ask an app admin to "
        "check the sign-in settings (OIDC_ISSUER and OIDC_AUDIENCE)."
    )
    st.button("Log out", on_click=st.logout)
    st.stop()


def auth_headers() -> dict[str, str]:
    if config.AUTH_MODE == "dev":
        return {"X-Dev-User": st.session_state.get("dev_user", DEV_USERNAMES[0])}
    # Saved at login because of expose_tokens = "access" in .streamlit/secrets.toml. Without
    # it there is no token; the API then answers 401 and the user is asked to log in again.
    token = st.user.tokens.get("access")
    return {"Authorization": f"Bearer {token}"} if token else {}


def current_user() -> dict:
    """The /me response, loaded once per run by app.py."""
    return st.session_state["me"]
