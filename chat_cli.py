"""Terminal-based chat client for PinionAI using AsyncPinionAIClient.

Usage:
    python chat_cli.py

Controls:
    /end    - end chat session and exit
    /continue - continue polling or force refresh

This client uses AsyncPinionAIClient and interacts via stdin/stdout.
"""
__lazy_modules__ = {
    "pinionai.file_type_detection",
}

import argparse
import asyncio
import getpass
import os
import threading
import time
from typing import Any

from dotenv import load_dotenv

from agent_selection import (
    get_available_agents,
    merge_agent_capabilities,
    resolve_agent,
)
from customer_session_gate import RESUME_NEEDS_A_TURN, resume_needs_a_turn
from chat_streaming import process_user_input_with_runtime_stream
from pinionai import AsyncPinionAIClient
from pinionai.exceptions import PinionAIConfigurationError, PinionAIError
from pinionai.file_type_detection import is_text_file_type

load_dotenv()

# Persistent event loop management 
_event_loop = None
_event_loop_lock = threading.Lock()

def get_event_loop():
    global _event_loop
    with _event_loop_lock:
        if _event_loop is None:
            _event_loop = asyncio.new_event_loop()
            threading.Thread(target=_event_loop.run_forever, daemon=True).start()
    return _event_loop

def run_coroutine_in_event_loop(coroutine):
    loop = get_event_loop()
    return asyncio.run_coroutine_threadsafe(coroutine, loop).result()

def poll_for_updates(client: AsyncPinionAIClient, timeout: int, http_poll_start: int = 30, http_poll_interval: int = 5):
    """Polls for updates and returns True if a rerun is needed."""
    start_time = time.time()
    next_http_poll_time = start_time + http_poll_start

    while time.time() - start_time < timeout:
        # Primary check: Has a gRPC message arrived recently?
        if (time.time() - client._grpc_last_update_time) < 2.0:
            return True
        # Fallback check: Poll HTTP endpoint
        now = time.time()
        if now >= next_http_poll_time:
            try:
                lastmodified_server, _ = run_coroutine_in_event_loop(client.get_latest_session_modification_time())
                if lastmodified_server and lastmodified_server != client.last_session_post_modified:
                    return True
                next_http_poll_time = now + http_poll_interval
            except Exception as e:
                print(f"Warning: Could not check for session updates: {e}")
                next_http_poll_time = now + http_poll_interval
        time.sleep(0.1)
    return False

def ensure_grpc_is_active(client: AsyncPinionAIClient):
    if not client._grpc_stub:
        try:
            is_started = run_coroutine_in_event_loop(client.start_grpc_client_listener(sender_id="user"))
            if is_started:
                print("Connecting to live agent...")
                return True
            else:
                print("Could not connect to live agent service.")
                return False
        except Exception as e:
            print(f"Failed to start gRPC listener: {e}")
            return False
    return True

def display_messages(messages, user_img=None, assistant_img=None):
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        file_type = message.get("file_type", "text/plain")
        prefix = "User: " if role == "user" else "Agent: "
        if role == "assistant" and not is_text_file_type(file_type):
            content = f"[{file_type} file response]"
        print(f"{prefix}{content}")


def print_agent_response(label, content, file_type):
    if is_text_file_type(file_type):
        print(f"{label}{content}")
    else:
        print(f"{label}[{file_type} file response]")

def process_cli_user_input(client, user_input, language, label, streaming, url_params=None):
    if not streaming:
        turn_kwargs: dict[str, Any] = {"sender": "user", "language": language}
        if url_params is not None:
            turn_kwargs["url_params"] = url_params
        response, file_type = run_coroutine_in_event_loop(
            client.process_user_input(user_input, **turn_kwargs)
        )
        print_agent_response(label, response, file_type)
        return response, file_type

    streamed_parts = []

    def print_delta(text):
        if not streamed_parts:
            print(label, end="", flush=True)
        streamed_parts.append(text)
        print(text, end="", flush=True)

    response, file_type = process_user_input_with_runtime_stream(
        client,
        user_input,
        language,
        run_coroutine_in_event_loop,
        print_delta,
        url_params=url_params,
    )
    streamed_text = "".join(streamed_parts)
    if streamed_text and is_text_file_type(file_type) and streamed_text == response:
        print()
    else:
        if streamed_text:
            print()
        print_agent_response(label, response, file_type)
    return response, file_type

def print_customer_sessions(sessions: list[dict]) -> None:
    if not sessions:
        print("No saved customer sessions.")
    for session in sessions:
        print(f"  {session.get('name') or 'Untitled session'} [{session.get('uid')}]")
        if session.get("summary"):
            print(f"    {session['summary']}")

async def retire_client(old_client: AsyncPinionAIClient) -> None:
    """Ends the conversation that a resumed one replaces. A live agent on it is told the customer left, as
    /end does, and the client is closed even when ending the live-agent connection fails."""
    try:
        if hasattr(old_client, "end_grpc_chat_session"):
            await old_client.end_grpc_chat_session(send_goodbye=bool(getattr(old_client, "transfer_requested", "")))
    except Exception as e:
        print(f"Warning: could not end the previous conversation's live-agent connection: {e}")
    finally:
        if hasattr(old_client, "close"):
            await old_client.close()

def cleanup_client(client: AsyncPinionAIClient):
    """Clean up client resources, particularly the HTTP session."""
    try:
        if hasattr(client, '_http_session') and client._http_session:
            run_coroutine_in_event_loop(client._http_session.aclose())
    except Exception as e:
        print(f"Warning: Error closing HTTP session: {e}")

def select_agent_interactively(client: AsyncPinionAIClient, default_agent_id: str, url_params: str | None = None):
    """Offer account agents in the terminal, retaining the configured agent by default."""
    try:
        agents = run_coroutine_in_event_loop(get_available_agents(client))
    except Exception as e:
        print(f"Could not list available agents: {e}")
        return client
    if not agents:
        print("No agents were returned for this account.")
        return client

    default_agent = resolve_agent(agents, default_agent_id) if default_agent_id else None
    if default_agent is None:
        default_agent = agents[0]
    print("Available agents:")
    for index, agent in enumerate(agents, start=1):
        default_marker = " (default)" if agent["uid"] == default_agent["uid"] else ""
        print(f"  {index}. {agent['agent_name']} [{agent['uid']}]{default_marker}")

    selection = input("Select by number, name, or UID (Enter keeps default): ").strip()
    if not selection:
        selected_agent = default_agent
    elif selection.isdigit() and 1 <= int(selection) <= len(agents):
        selected_agent = agents[int(selection) - 1]
    else:
        selected_agent = resolve_agent(agents, selection)
        if selected_agent is None:
            print("Selection not found; keeping the default agent.")
            selected_agent = default_agent

    if selected_agent["uid"] == getattr(client, "_agent_id", default_agent_id):
        return client

    try:
        new_client = run_coroutine_in_event_loop(AsyncPinionAIClient.create(
            agent_id=selected_agent["uid"],
            host_url=os.environ.get("host_url"),
            client_id=os.environ.get("client_id"),
            client_secret=os.environ.get("client_secret"),
            version=os.environ.get("version", None),
            url_params=url_params,
        ))
        cleanup_client(client)
        return new_client
    except Exception as e:
        print(f"Failed to load selected agent: {e}")
        return client

def main():
    parser = argparse.ArgumentParser(description="CLI for interacting with an agent.")
    
    # Add the argument for the .aia file
    parser.add_argument(
        "-f", "--aia-file",
        type=str,
        help="Path to the .aia agent file to run. If provided, environment variables for client/agent IDs are ignored."
    )
    parser.add_argument(
        "-p", "--params", "--url-params",
        dest="url_params",
        type=str,
        default=None,
        help="URL parameters to pass to the agent (e.g. '?email=alan@pinionai.com&table=12&vin=500000343' or 'email=alan@pinionai.com')."
    )
    parser.add_argument(
        "-l", "--language", "--lang",
        dest="language",
        type=str,
        default=None,
        help="Language code for translation (e.g. 'es', 'fr', 'de')."
    )
    parser.add_argument(
        "--no-streaming",
        action="store_false",
        dest="streaming",
        help="Use the standard completed-response route instead of streaming supported response deltas.",
    )
    parser.set_defaults(streaming=True)
    # You might have other arguments, keep them here
    # parser.add_argument(...) 
    args = parser.parse_args()
    cli_url_params = args.url_params or os.environ.get("URL_PARAMS") or os.environ.get("url_params")
    cli_language = (
        args.language
        or os.environ.get("LANGUAGE")
        or os.environ.get("language")
        or None
    )

    def load_agent_from_aia_path(path: str):
        """Load an agent from a .aia file path. Returns client or None."""
        if not os.path.exists(path):
            print(f"Error: File not found at '{path}'")
            return None
        try:
            with open(path, "rb") as f:
                raw = f.read()
            file_text = raw.decode("utf-8")
            client, init_message = run_coroutine_in_event_loop(AsyncPinionAIClient.create_from_stream(
                file_stream=file_text,
                host_url=os.environ.get("host_url"),
                url_params=cli_url_params
            ))
            if client:
                return client
            if init_message == 'key_secret required for private version':
                print("This AIA file requires a key_secret to decrypt.")
                for attempt in range(3):
                    key_secret = getpass.getpass("Enter key_secret: ")
                    if not key_secret:
                        print("No key_secret entered; try again.")
                        continue
                    try:
                        client, init_message = run_coroutine_in_event_loop(AsyncPinionAIClient.create_from_stream(
                            file_stream=file_text,
                            host_url=os.environ.get("host_url"),
                            key_secret=key_secret,
                            url_params=cli_url_params
                        ))
                        if client:
                            return client
                        else:
                            print(f"Failed to load agent: {init_message}")
                    except PinionAIError as e:
                        print(f"Failed to decrypt AIA file with provided key_secret: {e}")
                print("Exceeded key_secret attempts. Aborting.")
                return None
            else:
                print(f"Could not create agent from file: {init_message}")
                return None
        except PinionAIError as e:
            print(f"Failed to initialize PinionAI client from AIA file: {e}")
            return None
        except Exception as e:
            print(f"Unexpected error while reading AIA file: {e}")
            return None

    client = None
    # Try AIA file from CLI flag first
    if args.aia_file:
        print(f"Loading agent from file: {args.aia_file}")
        client = load_agent_from_aia_path(args.aia_file)

    # If no AIA file or it failed, try env-based creation (only if all required env vars are present)
    if client is None:
        agent_id = os.environ.get("agent_id")
        host_url = os.environ.get("host_url")
        client_id = os.environ.get("client_id")
        client_secret = os.environ.get("client_secret")
        
        # Check if all required environment variables are set
        if agent_id and host_url and client_id and client_secret:
            try:
                client = run_coroutine_in_event_loop(AsyncPinionAIClient.create(
                    agent_id=agent_id,
                    host_url=host_url,
                    client_id=client_id,
                    client_secret=client_secret,
                    version=os.environ.get("version", None),
                    url_params=cli_url_params
                ))
                client = select_agent_interactively(client, agent_id, url_params=cli_url_params)
            except (PinionAIConfigurationError, Exception) as e:
                print(f"Failed to initialize PinionAI client from environment: {e}")
                client = None
        
        # If env-based creation failed or env vars are missing, prompt for AIA file
        if client is None:
            if not (agent_id and host_url and client_id and client_secret):
                print("Environment variables (client_id, client_secret, agent_id, host_url) not found.")
            aia_path = input("Enter path to .aia file to load the agent (or leave empty to abort): ").strip()
            if aia_path:
                client = load_agent_from_aia_path(aia_path)
            else:
                print("No .aia file provided. Exiting.")
                return

    var = client.var
    if cli_language:
        client.var["user_language"] = cli_language
    elif client.var.get("user_language"):
        cli_language = client.var.get("user_language")

    print(var.get("agentTitle"),"PinionAI Terminal Chat")
    print(var.get("agentSubtitle"))
    print("Type your message and press Enter.")
    print("Commands:")
    print("  /load <path> - load a new agent from an AIA file")
    print("  /add <path>  - merge an AIA agent into the current session")
    print("  /merge <name or uid> - merge an available account agent into this session")
    print("  /agents      - list available account agents")
    print("  /lang [code] - view or set language code (e.g. 'es', 'fr', or 'none')")
    print("  /login       - sign in to a customer account and link this session")
    print("  /register    - register a new customer account and link this session")
    print("  /sessions    - list this customer's saved sessions")
    print("  /resume <uid> - resume one of this customer's saved sessions")
    print("  /logout      - sign out of customer session history")
    print("  /end         - end chat session and exit")
    print("  /continue    - continue polling or force refresh")
    
    user_img = var.get("userImage")
    assistant_img = var.get("assistImage")

    # If there's an agentStart message, show it
    if not client.chat_messages and var.get("agentStart"):
        client.add_message_to_history("assistant", var["agentStart"])

    display_messages(client.get_chat_messages_for_display(), user_img, assistant_img)

    while True:
        try:
            prompt = input("You: ")
        except EOFError:
            print("EOF received, exiting.")
            cleanup_client(client)
            break

        if not prompt:
            continue
        
        trimmed_prompt = prompt.strip().lower()
        if trimmed_prompt == "/end":
            run_coroutine_in_event_loop(client.end_grpc_chat_session())
            print("Chat ended.")
            cleanup_client(client)
            break
        if trimmed_prompt == "/continue":
            print("Continuing / refreshing...")
            # show any new messages
            if poll_for_updates(client, timeout=5):
                display_messages(client.get_chat_messages_for_display(), user_img, assistant_img)
            continue

        if trimmed_prompt == "/login":
            if not (hasattr(client, "_customer_access_token") or hasattr(client, "login_customer")):
                print("Customer authentication is not supported by the current client library.")
                continue
            try:
                auth_type = client.var.get("resumeSessionAuthType") or "none"
                if auth_type == "phone_otp":
                    if not hasattr(client, "request_customer_otp") or not hasattr(client, "verify_customer_otp"):
                        print("Phone authentication is not supported by the current client library.")
                        continue
                    pathway = input("Sign in with phone or email [phone]: ").strip().lower()
                    if pathway == "email":
                        email = input("Saved email: ").strip()
                        challenge_id = run_coroutine_in_event_loop(
                            client.request_customer_otp("", email=email, channel="email")
                        )
                        print("If the email address is eligible, a verification code has been sent.")
                    else:
                        phone = input("Saved phone number: ").strip()
                        challenge_id = run_coroutine_in_event_loop(client.request_customer_otp(phone))
                        print("If the phone number is eligible, a verification code has been sent.")
                    code = getpass.getpass("Verification code: ").strip()
                    run_coroutine_in_event_loop(client.verify_customer_otp(challenge_id, code))
                elif auth_type == "password":
                    if not hasattr(client, "login_customer"):
                        print("Password authentication is not supported by the current client library.")
                        continue
                    identifier = input("Phone, email or ID: ").strip()
                    password = getpass.getpass("Customer password: ")
                    run_coroutine_in_event_loop(client.login_customer(identifier, password))
                else:
                    print("Customer session history sign-in is disabled for this agent.")
                    continue
                print("Signed in. This active conversation is linked to your customer account.")
                if hasattr(client, "list_customer_sessions"):
                    print_customer_sessions(run_coroutine_in_event_loop(client.list_customer_sessions()))
            except Exception as e:
                print(f"Customer sign-in failed: {e}")
            continue

        if trimmed_prompt == "/register":
            if not (
                hasattr(client, "_customer_access_token")
                or hasattr(client, "register_customer")
                or hasattr(client, "register_customer_otp")
            ):
                print("Customer registration is not supported by the current client library.")
                continue
            try:
                auth_type = client.var.get("resumeSessionAuthType") or "none"
                if auth_type == "phone_otp":
                    if not hasattr(client, "register_customer_otp") or not hasattr(client, "verify_customer_otp"):
                        print("Phone registration is not supported by the current client library.")
                        continue
                    phone = input("Phone number (+15551234567): ").strip()
                    email = input("Email: ").strip()
                    first_name = input("First name: ").strip()
                    last_name = input("Last name: ").strip()
                    pathway = input("Send code by phone or email [phone]: ").strip().lower()
                    challenge_id = run_coroutine_in_event_loop(
                        client.register_customer_otp(
                            phone,
                            first_name=first_name,
                            last_name=last_name,
                            email=email,
                            channel="email" if pathway == "email" else "phone",
                        )
                    )
                    print("Verification code has been sent.")
                    code = getpass.getpass("Verification code: ").strip()
                    run_coroutine_in_event_loop(client.verify_customer_otp(challenge_id, code))
                elif auth_type == "password":
                    if not hasattr(client, "register_customer"):
                        print("Password registration is not supported by the current client library.")
                        continue
                    identifier = input("Phone or email: ").strip()
                    password = getpass.getpass("Password: ")
                    first_name = input("First name: ").strip()
                    last_name = input("Last name: ").strip()
                    run_coroutine_in_event_loop(
                        client.register_customer(identifier, password, first_name=first_name, last_name=last_name)
                    )
                else:
                    print("Customer registration is disabled for this agent.")
                    continue
                print("Registered and signed in. This active conversation is linked to your customer account.")
                if hasattr(client, "list_customer_sessions"):
                    print_customer_sessions(run_coroutine_in_event_loop(client.list_customer_sessions()))
            except Exception as e:
                print(f"Customer registration failed: {e}")
            continue

        if trimmed_prompt == "/sessions":
            if not getattr(client, "_customer_access_token", None):
                print("Sign in first with /login.")
                continue
            if not hasattr(client, "list_customer_sessions"):
                print("Listing customer sessions is not supported by the current client library.")
                continue
            try:
                print_customer_sessions(run_coroutine_in_event_loop(client.list_customer_sessions()))
            except Exception as e:
                print(f"Could not list customer sessions: {e}")
            continue

        if trimmed_prompt.startswith("/resume "):
            if not getattr(client, "_customer_access_token", None):
                print("Sign in first with /login.")
                continue
            if not hasattr(client, "resume_customer_session"):
                print("Resuming customer sessions is not supported by the current client library.")
                continue
            session_uid = prompt.strip().split(maxsplit=1)[1]
            if resume_needs_a_turn(client, session_uid):
                print(RESUME_NEEDS_A_TURN)
                continue
            try:
                # The API checks that the session belongs to this customer, however old it is.
                resumed_client = run_coroutine_in_event_loop(client.resume_customer_session(session_uid))
            except Exception as e:
                if getattr(e, "status_code", None) == 404:
                    print("That session is not in your customer history. Use /sessions to list available sessions.")
                else:
                    print(f"Could not resume customer session: {e}")
                continue
            old_client, client = client, resumed_client
            run_coroutine_in_event_loop(retire_client(old_client))
            var = client.var
            user_img = var.get("userImage")
            assistant_img = var.get("assistImage")
            if cli_language:
                client.var["user_language"] = cli_language
            print(f"Resumed {client.var.get('sessionName') or session_uid}.")
            display_messages(client.get_chat_messages_for_display(), user_img, assistant_img)
            continue

        if trimmed_prompt == "/logout":
            if not getattr(client, "_customer_access_token", None):
                print("Not signed in to customer session history.")
                continue
            try:
                if hasattr(client, "logout_customer"):
                    run_coroutine_in_event_loop(client.logout_customer())
            except Exception as e:
                print(f"The server could not confirm the sign-out: {e}")
            if getattr(client, "_customer_access_token", None):
                client._customer_access_token = None  # older client libraries keep a token the API rejected
            print("Signed out. This conversation remains linked to your customer account.")
            continue

        if trimmed_prompt == "/lang" or trimmed_prompt == "/language":
            print(f"Current language: {cli_language or client.var.get('user_language') or 'default (en)'}")
            continue

        if trimmed_prompt.startswith("/lang ") or trimmed_prompt.startswith("/language "):
            parts = prompt.strip().split(maxsplit=1)
            val = parts[1].strip() if len(parts) > 1 else ""
            if val.lower() in ("none", "off", "reset", "clear", "en", "default"):
                cli_language = None
                if client:
                    client.var.pop("user_language", None)
                print("Language translation disabled (English core).")
            elif val:
                cli_language = val.lower()
                if client:
                    client.var["user_language"] = cli_language
                print(f"Language set to: {cli_language}")
            else:
                print(f"Current language: {cli_language or client.var.get('user_language') or 'default (en)'}")
            continue

        if trimmed_prompt == "/agents" or trimmed_prompt == "/merge" or trimmed_prompt.startswith("/merge "):
            try:
                agents = run_coroutine_in_event_loop(get_available_agents(client))
                if not agents:
                    print("No agents were returned for this account.")
                    continue
                print("Available agents:")
                for agent in agents:
                    print(f"  {agent['agent_name']} [{agent['uid']}]")
                if trimmed_prompt == "/agents":
                    print("Use /merge <name or uid> to add an agent's capabilities.")
                    continue

                identifier = prompt.strip()[len("/merge"):].strip()
                if not identifier:
                    identifier = input("Agent name or UID to merge: ").strip()
                selected_agent = resolve_agent(agents, identifier)
                if selected_agent is None:
                    print("Agent not found; use /agents to see available agents.")
                    continue
                run_coroutine_in_event_loop(merge_agent_capabilities(
                    client,
                    selected_agent["uid"],
                    host_url=os.environ.get("host_url"),
                    client_id=os.environ.get("client_id"),
                    client_secret=os.environ.get("client_secret"),
                    version=os.environ.get("version", None),
                ))
                print(f"Capabilities from {selected_agent['agent_name']} merged into the current session.")
                var = client.var
                user_img = var.get("userImage")
                assistant_img = var.get("assistImage")
            except Exception as e:
                print(f"Could not merge selected agent: {e}")
            continue
        
        if trimmed_prompt.startswith("/load "):
            aia_path = prompt.strip()[6:].strip()
            if not os.path.exists(aia_path):
                print(f"Error: File not found at '{aia_path}'")
                continue
            try:
                with open(aia_path, "rb") as f:
                    raw = f.read()
                file_text = raw.decode("utf-8")
                new_client, init_message = run_coroutine_in_event_loop(AsyncPinionAIClient.create_from_stream(
                    file_stream=file_text,
                    host_url=os.environ.get("host_url"),
                    url_params=cli_url_params
                ))
                if init_message == 'key_secret required for private version':
                    print("This AIA file is private and requires a secret key to decrypt.")
                    key_secret = getpass.getpass("Enter key_secret: ")
                    new_client, init_message = run_coroutine_in_event_loop(AsyncPinionAIClient.create_from_stream(
                        file_stream=file_text,
                        host_url=os.environ.get("host_url"),
                        key_secret=key_secret,
                        url_params=cli_url_params
                    ))
                if new_client:
                    cleanup_client(client)
                    client = new_client
                    var = client.var
                    user_img = var.get("userImage")
                    assistant_img = var.get("assistImage")
                    print(f"Loaded agent from {aia_path}: {client.var.get('agentTitle', 'Agent')}")
                else:
                    print(f"Could not load agent: {init_message}")
            except Exception as e:
                print(f"Error loading AIA file: {e}")
            continue

        if trimmed_prompt.startswith("/add "):
            aia_path = prompt.strip()[5:].strip()
            if not os.path.exists(aia_path):
                print(f"Error: File not found at '{aia_path}'")
                continue
            try:
                with open(aia_path, "rb") as f:
                    raw = f.read()
                file_text = raw.decode("utf-8")
                
                result_msg = run_coroutine_in_event_loop(client.add_agent_from_aia(
                    file_stream=file_text
                ))

                if result_msg == 'key_secret required for private version':
                    print("This AIA file is private and requires a secret key to decrypt.")
                    key_secret = getpass.getpass("Enter key_secret: ")
                    result_msg = run_coroutine_in_event_loop(client.add_agent_from_aia(
                        file_stream=file_text,
                        key_secret=key_secret
                    ))
                
                if "Error" not in result_msg:
                    print(f"Success: {result_msg}")
                    var = client.var
                    user_img = var.get("userImage")
                    assistant_img = var.get("assistImage")
                else:
                    print(f"Merge failed: {result_msg}")
            except Exception as e:
                print(f"Error merging AIA file: {e}")
            continue

        # Add user message
        client.add_message_to_history("user", prompt)
        # print(f"You: {prompt}")

        if client.transfer_requested:
            if ensure_grpc_is_active(client):
                run_coroutine_in_event_loop(client.update_pinion_session())
                run_coroutine_in_event_loop(client.send_grpc_message(prompt))
                if poll_for_updates(client, timeout=180):
                    display_messages(client.get_chat_messages_for_display(), user_img, assistant_img)
                else:
                    print("No new messages in the last 3 minutes. Type /continue or /end.")
            else:
                print("Could not connect to live agent service.")
        else:
            # AI flow
            try:
                full_ai_response_string, full_ai_file_type = process_cli_user_input(
                    client,
                    prompt,
                    cli_language,
                    "Agent: ",
                    args.streaming,
                    url_params=cli_url_params,
                )
                run_coroutine_in_event_loop(client.update_pinion_session())

                while client.next_intent:
                    follow_up_response, follow_up_file_type = process_cli_user_input(
                        client,
                        "",
                        cli_language,
                        "Agent (follow-up): ",
                        args.streaming,
                        url_params=cli_url_params,
                    )
                    run_coroutine_in_event_loop(client.update_pinion_session())

                # After AI response, check if transfer requested
                if client.transfer_requested:
                    if ensure_grpc_is_active(client):
                        print("Transfer to live agent initiated... Waiting for agent to connect.")
                        if poll_for_updates(client, timeout=180):
                            display_messages(client.get_chat_messages_for_display(), user_img, assistant_img)
                        else:
                            print("No new messages in the last 3 minutes. Type /continue or /end.")
                    else:
                        print("Could not connect to live agent service for transfer.")
            except PinionAIError as e:
                print(f"Error from PinionAI: {e}")
            except Exception as e:
                print(f"Unexpected error: {e}")

if __name__ == "__main__":
    main()