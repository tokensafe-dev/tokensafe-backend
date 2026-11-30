"""Session binding for the §4.5 sandbox hook.

The runtime cannot open the application's transaction itself: a connection it
opened would be a different transaction from the one the app's session uses. The
adopter's ``sandbox_run`` hook opens the transaction and binds the session-scoped
object here; the request handler reads it back with :func:`current_sandbox_session`.
A context variable works for both binding families: ASGI dispatch runs in the same
task, and WSGI dispatch copies the context into the worker thread.
"""

from contextvars import ContextVar, Token
from typing import Any, Optional

_current_session: ContextVar[Optional[Any]] = ContextVar("tokensafe_sandbox_session", default=None)


def bind_sandbox_session(session: Any) -> Token:
    """Binds the transaction-scoped session for the current dispatch."""
    return _current_session.set(session)


def reset_sandbox_session(token: Token) -> None:
    """Restores the previous binding (always call this in a finally block)."""
    _current_session.reset(token)


def current_sandbox_session() -> Optional[Any]:
    """Returns the sandbox-bound session, or None outside a sandbox window."""
    return _current_session.get()
