from collections.abc import Callable
from typing import Any, Optional, Tuple


def process_user_input_with_runtime_stream(
    client: Any,
    user_input: str,
    language: Optional[str],
    run_coroutine: Callable[[Any], Any],
    on_delta: Callable[[str], None],
    url_params: Any = None,
    url_parameters: Any = None,
) -> Tuple[str, str]:
    if url_params is None:
        url_params = url_parameters
    event_kwargs: dict[str, Any] = {"sender": "user", "language": language}
    if url_params is not None:
        event_kwargs["url_params"] = url_params
    events = client.process_user_input_events(user_input, **event_kwargs)
    completed_turn = None

    while True:
        try:
            event = run_coroutine(events.__anext__())
        except StopAsyncIteration:
            break

        if event.type == "prompt.delta" and event.data.get("user_visible"):
            text = event.data.get("text")
            if isinstance(text, str) and text:
                on_delta(text)
        elif event.type == "turn.completed":
            completed_turn = event.data

    if completed_turn is None:
        raise RuntimeError("The agent turn ended without a completed response.")

    return completed_turn["response"], completed_turn["file_type"]
