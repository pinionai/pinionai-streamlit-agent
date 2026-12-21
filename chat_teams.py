"""Microsoft Teams chat client for PinionAI using AsyncPinionAIClient.

Usage:
    Set TEAMS_APP_ID and TEAMS_APP_PASSWORD in your environment.
    python chat_teams.py

This client uses botbuilder-core and botbuilder-integration-aiohttp.
It supports loading agents from uploaded .aia files.
"""
__lazy_modules__ = {
    "mimetypes",
    "httpx",
    "pinionai.file_type_detection",
}

import logging
import mimetypes
import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx
from aiohttp import web
from botbuilder.core import (
    ActivityHandler,
    BotFrameworkAdapter,
    BotFrameworkAdapterSettings,
    TurnContext,
)
from botbuilder.schema import Activity, ActivityTypes, Attachment
from dotenv import load_dotenv

from agent_selection import (
    get_available_agents,
    merge_agent_capabilities,
    resolve_agent,
)
from customer_session_gate import RESUME_NEEDS_A_TURN, resume_needs_a_turn
from pinionai import AsyncPinionAIClient
from pinionai.exceptions import PinionAIError
from pinionai.file_type_detection import is_text_file_type

# Load environment variables
load_dotenv()

# Logging setup
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Teams configuration
APP_ID = os.environ.get("TEAMS_APP_ID", "")
APP_PASSWORD = os.environ.get("TEAMS_APP_PASSWORD", "")
PORT = int(os.environ.get("PORT", 3978))

SETTINGS = BotFrameworkAdapterSettings(APP_ID, APP_PASSWORD)
ADAPTER = BotFrameworkAdapter(SETTINGS)

# Session management: conversation_id -> AsyncPinionAIClient
sessions = {}

# Conversation language preferences: conversation_id -> language_code (e.g. 'es', 'fr')
conversation_languages: dict[str, str] = {}

# State management for private AIA files: conversation_id -> { "file_content": ..., "awaiting_secret": True, "is_merge": False }
pending_agents = {}

# Turns in progress per client (by id). A client that a resume or !agent replaces is closed only once its
# last turn has finished, so a message still being answered never finds its client closed under it.
active_turns: dict[int, int] = {}
retired_clients: dict[int, AsyncPinionAIClient] = {}


async def _close_client(old_client: AsyncPinionAIClient) -> None:
    """A live agent on the replaced conversation is told the customer left (as !end does); the client is
    closed even when ending the live-agent connection fails."""
    try:
        if hasattr(old_client, "end_grpc_chat_session"):
            await old_client.end_grpc_chat_session(send_goodbye=bool(getattr(old_client, "transfer_requested", "")))
    except Exception as e:
        logger.warning(f"Could not end the live-agent connection of a replaced conversation: {e}")
    finally:
        try:
            await old_client.close()
        except Exception as e:
            logger.warning(f"Could not close a replaced client: {e}")


async def retire_client(old_client: AsyncPinionAIClient) -> None:
    if active_turns.get(id(old_client)):
        retired_clients[id(old_client)] = old_client
        return
    await _close_client(old_client)


@asynccontextmanager
async def client_turn(p_client: AsyncPinionAIClient):
    key = id(p_client)
    active_turns[key] = active_turns.get(key, 0) + 1
    try:
        yield p_client
    finally:
        active_turns[key] -= 1
        if not active_turns[key]:
            del active_turns[key]
            retired = retired_clients.pop(key, None)
            if retired is not None:
                await _close_client(retired)

async def send_agent_response(turn_context: TurnContext, content: str, file_type: str) -> None:
    """Send readable responses as text and file URLs as Teams attachments."""
    file_type = file_type or "text/plain"
    if content.startswith(("http://", "https://")) and (
        not is_text_file_type(file_type) or file_type == "text/csv"
    ):
        filename = os.path.basename(content.split("?", 1)[0]) or "response"
        if not os.path.splitext(filename)[1]:
            extension = mimetypes.guess_extension(file_type) or ""
            filename = f"{filename}{extension}"
        attachment = Attachment(
            content_type=file_type,
            content_url=content,
            name=filename,
        )
        await turn_context.send_activity(
            Activity(type=ActivityTypes.message, attachments=[attachment])
        )
        return

    if is_text_file_type(file_type):
        await turn_context.send_activity(content)
        return

    await turn_context.send_activity(
        f"Received a {file_type} file response, but it is not available as a URL for Teams."
    )


async def get_client(conversation_id: str) -> AsyncPinionAIClient:
    """Gets or initializes the PinionAI client for a given conversation."""
    if conversation_id in sessions:
        return sessions[conversation_id]
    
    # Try to initialize from environment variables
    agent_id = os.environ.get("agent_id")
    host_url = os.environ.get("host_url")
    client_id = os.environ.get("client_id")
    client_secret = os.environ.get("client_secret")
    url_params = os.environ.get("URL_PARAMS") or os.environ.get("url_params")
    
    if agent_id and host_url and client_id and client_secret:
        try:
            logger.info(f"Initializing default agent for conversation {conversation_id}")
            client = await AsyncPinionAIClient.create(
                agent_id=agent_id,
                host_url=host_url,
                client_id=client_id,
                client_secret=client_secret,
                version=os.environ.get("version", None),
                url_params=url_params,
            )
            # Add initial greeting if defined
            if not client.chat_messages and client.var.get("agentStart"):
                client.add_message_to_history("assistant", client.var["agentStart"])
            
            sessions[conversation_id] = client
            return client
        except Exception as e:
            logger.error(f"Failed to auto-initialize client for {conversation_id}: {e}")
    
    return None

def is_personal_conversation(turn_context: TurnContext) -> bool:
    return getattr(turn_context.activity.conversation, "conversation_type", None) == "personal"

def customer_sessions_message(customer_sessions: list[dict]) -> str:
    if not customer_sessions:
        return "No saved customer sessions."
    lines = ["Your saved sessions:"]
    for session in customer_sessions[:20]:
        lines.append(f"- {session.get('name') or 'Untitled session'} ({session['uid']})")
        if session.get("summary"):
            lines.append(f"  {session['summary'][:300]}")
    return "\n".join(lines)

async def send_customer_login_card(turn_context: TurnContext) -> None:
    card = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.5",  # Input.Text style "password" is an Adaptive Cards 1.5 feature
        "body": [
            {"type": "TextBlock", "text": "Customer sign-in", "weight": "Bolder"},
            {
                "type": "Input.Text",
                "id": "identifier",
                "label": "Phone, email or ID",
                "isRequired": True,
                "errorMessage": "Enter your customer identifier.",
            },
            {
                "type": "Input.Text",
                "id": "password",
                "label": "Password",
                "style": "password",
                "isRequired": True,
                "errorMessage": "Enter your password.",
            },
        ],
        "actions": [
            {
                "type": "Action.Submit",
                "title": "Sign in",
                "data": {"action": "customer_login"},
            }
        ],
    }
    await turn_context.send_activity(
        Activity(
            type=ActivityTypes.message,
            attachments=[
                Attachment(
                    content_type="application/vnd.microsoft.card.adaptive",
                    content=card,
                )
            ],
        )
    )

async def send_customer_portal_link(turn_context: TurnContext) -> None:
    portal_url = os.environ.get("PINION_CUSTOMER_PORTAL_URL", "").strip()
    try:
        parsed_url = urlsplit(portal_url)
    except ValueError:
        parsed_url = urlsplit("")
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        await turn_context.send_activity(
            "Customer sign-in is not configured. Contact the workspace administrator."
        )
        return
    await turn_context.send_activity(
        f"Sign in with your phone or email in the customer portal to access session history: {portal_url}"
    )

class PinionAIBot(ActivityHandler):
    async def on_message_activity(self, turn_context: TurnContext):
        conversation_id = turn_context.activity.conversation.id
        text = turn_context.activity.text.strip() if turn_context.activity.text else ""

        submitted_value = turn_context.activity.value
        if isinstance(submitted_value, dict) and submitted_value.get("action") == "customer_login":
            if not is_personal_conversation(turn_context):
                await turn_context.send_activity("Customer sign-in is available only in a personal chat.")
                return
            password = str(submitted_value.get("password") or "")
            try:
                p_client = await get_client(conversation_id)
                if not p_client:
                    raise RuntimeError("No agent is available for this personal chat.")
                if not hasattr(p_client, "login_customer"):
                    await turn_context.send_activity("Customer authentication is not supported by the current client library.")
                    return
                if (p_client.var.get("resumeSessionAuthType") or "none") != "password":
                    await send_customer_portal_link(turn_context)
                    return
                await p_client.login_customer(
                    str(submitted_value.get("identifier") or "").strip(),
                    password,
                )
                customer_sessions = (
                    await p_client.list_customer_sessions()
                    if hasattr(p_client, "list_customer_sessions")
                    else []
                )
                await turn_context.send_activity(
                    "Signed in. This active conversation is linked to your customer account.\n\n"
                    + customer_sessions_message(customer_sessions)
                )
            except Exception as e:
                await turn_context.send_activity(f"Customer sign-in failed: {e}")
            return
        
        # 1. Handle Secret Key for private AIA files
        if conversation_id in pending_agents and pending_agents[conversation_id].get("awaiting_secret"):
            pending = pending_agents.pop(conversation_id)
            try:
                if pending.get("is_merge"):
                    await turn_context.send_activity("Decrypting and merging agent...")
                    result_msg = await sessions[conversation_id].add_agent_from_aia(
                        file_stream=pending["file_content"],
                        key_secret=text
                    )
                    if "Error" not in result_msg:
                        await turn_context.send_activity(f"Agent merged successfully: {result_msg}")
                    else:
                        await turn_context.send_activity(f"Failed to merge agent: {result_msg}")
                else:
                    await turn_context.send_activity("Decrypting and loading agent...")
                    p_client, init_message = await AsyncPinionAIClient.create_from_stream(
                        file_stream=pending["file_content"],
                        host_url=os.environ.get("host_url"),
                        key_secret=text,
                        url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params")
                    )
                    if p_client:
                        sessions[conversation_id] = p_client
                        greeting = p_client.var.get("agentStart", "Agent loaded successfully!")
                        await turn_context.send_activity(f"**{p_client.var.get('agentTitle', 'Agent')}** loaded.\n\n{greeting}")
                    else:
                        await turn_context.send_activity(f"Failed to load agent: {init_message}")
            except Exception as e:
                logger.error(f"Error loading agent with secret: {e}")
                await turn_context.send_activity(f"Error loading agent: {e}")
            return

        # 2. Handle AIA File Uploads
        if turn_context.activity.attachments:
            for attachment in turn_context.activity.attachments:
                if attachment.name and attachment.name.endswith(".aia"):
                    file_url = attachment.content_url
                    async with httpx.AsyncClient() as http_client:
                        try:
                            # Note: Teams file downloads might require Auth headers if not public
                            # For simplicity, we assume the URL is accessible or handle it here
                            response = await http_client.get(file_url)
                            response.raise_for_status()
                            file_content = response.text
                            
                            if conversation_id in sessions:
                                # Additive merge
                                result_msg = await sessions[conversation_id].add_agent_from_aia(
                                    file_stream=file_content
                                )
                                if result_msg == 'key_secret required for private version':
                                    pending_agents[conversation_id] = {
                                        "file_content": file_content,
                                        "awaiting_secret": True,
                                        "is_merge": True
                                    }
                                    await turn_context.send_activity("This AIA file is private and requires a secret key to merge. Please reply with the key.")
                                    return
                                elif "Error" not in result_msg:
                                    await turn_context.send_activity(f"Agent merged successfully: {result_msg}")
                                    return
                                else:
                                    await turn_context.send_activity(f"Could not merge agent: {result_msg}")
                            else:
                                # Load new session
                                p_client, init_message = await AsyncPinionAIClient.create_from_stream(
                                    file_stream=file_content,
                                    host_url=os.environ.get("host_url"),
                                    url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params")
                                )
                                
                                if init_message == 'key_secret required for private version':
                                    pending_agents[conversation_id] = {
                                        "file_content": file_content,
                                        "awaiting_secret": True,
                                        "is_merge": False
                                    }
                                    await turn_context.send_activity("This AIA file is private and requires a secret key. Please reply with the key.")
                                    return
                                elif p_client:
                                    sessions[conversation_id] = p_client
                                    greeting = p_client.var.get("agentStart", "Agent loaded successfully!")
                                    await turn_context.send_activity(f"**{p_client.var.get('agentTitle', 'Agent')}** loaded from file.\n\n{greeting}")
                                    return
                                else:
                                    await turn_context.send_activity(f"Could not load agent: {init_message}")
                        except Exception as e:
                            logger.error(f"Error downloading/processing AIA file: {e}")
                            await turn_context.send_activity(f"Error processing AIA file: {e}")
                    return

        if not text:
            return

        # 3. Handle Commands
        if text.lower() == "!customer-login":
            if not is_personal_conversation(turn_context):
                await turn_context.send_activity("For privacy, customer sign-in is available only in a personal chat.")
                return
            p_client = await get_client(conversation_id)
            if not p_client:
                await turn_context.send_activity("No agent is available for this personal chat.")
                return
            has_customer_support = hasattr(p_client, "_customer_access_token") or hasattr(p_client, "login_customer")
            if not has_customer_support:
                await turn_context.send_activity("Customer session history sign-in is disabled for this agent.")
                return
            auth_type = p_client.var.get("resumeSessionAuthType") or "none"
            if auth_type == "password":
                await send_customer_login_card(turn_context)
            elif auth_type == "phone_otp":
                await send_customer_portal_link(turn_context)
            else:
                await turn_context.send_activity("Customer session history sign-in is disabled for this agent.")
            return

        if text.lower() == "!customer-sessions":
            if not is_personal_conversation(turn_context):
                await turn_context.send_activity("For privacy, session history is available only in a personal chat.")
                return
            p_client = sessions.get(conversation_id)
            if not p_client or not getattr(p_client, "_customer_access_token", None):
                await turn_context.send_activity("Sign in first with !customer-login.")
                return
            if not hasattr(p_client, "list_customer_sessions"):
                await turn_context.send_activity("Customer sessions are not supported by the current client library.")
                return
            try:
                await turn_context.send_activity(
                    customer_sessions_message(await p_client.list_customer_sessions())
                )
            except Exception as e:
                await turn_context.send_activity(f"Could not load customer sessions: {e}")
            return

        if text.lower().startswith("!customer-resume "):
            if not is_personal_conversation(turn_context):
                await turn_context.send_activity("For privacy, session history is available only in a personal chat.")
                return
            p_client = sessions.get(conversation_id)
            if not p_client or not getattr(p_client, "_customer_access_token", None):
                await turn_context.send_activity("Sign in first with !customer-login.")
                return
            if not hasattr(p_client, "resume_customer_session"):
                await turn_context.send_activity("Resuming customer sessions is not supported by the current client library.")
                return
            session_uid = text.split(maxsplit=1)[1].strip()
            if resume_needs_a_turn(p_client, session_uid):
                await turn_context.send_activity(RESUME_NEEDS_A_TURN)
                return
            try:
                # The API checks that the session belongs to this customer, however old it is.
                resumed_client = await p_client.resume_customer_session(session_uid)
            except Exception as e:
                if getattr(e, "status_code", None) == 404:
                    await turn_context.send_activity(
                        "That session is not in your customer history. Use !customer-sessions first."
                    )
                else:
                    await turn_context.send_activity(f"Could not resume customer session: {e}")
                return
            sessions[conversation_id] = resumed_client
            await retire_client(p_client)
            await turn_context.send_activity(
                f"Resumed {resumed_client.var.get('sessionName') or session_uid}."
            )
            return

        if text.lower() == "!customer-logout":
            if not is_personal_conversation(turn_context):
                await turn_context.send_activity("For privacy, customer session history is available only in a personal chat.")
                return
            p_client = sessions.get(conversation_id)
            if not p_client or not getattr(p_client, "_customer_access_token", None):
                await turn_context.send_activity("Not signed in to customer session history.")
                return
            try:
                if hasattr(p_client, "logout_customer"):
                    await p_client.logout_customer()
            except Exception as e:
                logger.warning(f"Customer sign-out was not confirmed: {e}")
            if getattr(p_client, "_customer_access_token", None):
                p_client._customer_access_token = None  # older client libraries keep a token the API rejected
            await turn_context.send_activity(
                "Signed out. This conversation remains linked to your customer account."
            )
            return

        if text.lower() in ["/end", "!end"]:
            conversation_languages.pop(conversation_id, None)
            if conversation_id in sessions:
                await sessions[conversation_id].end_grpc_chat_session()
                del sessions[conversation_id]
                await turn_context.send_activity("Conversation ended and session cleared.")
            else:
                await turn_context.send_activity("No active session to end.")
            return

        if text.lower() in ["!lang", "!language", "/lang"]:
            curr = (
                conversation_languages.get(conversation_id)
                or getattr(turn_context.activity, "locale", None)
                or os.environ.get("LANGUAGE")
                or os.environ.get("language")
                or (sessions[conversation_id].var.get("user_language") if conversation_id in sessions else None)
                or "default (en)"
            )
            await turn_context.send_activity(f"Current language for this conversation: **{curr}**.")
            return

        if text.lower().startswith("!lang ") or text.lower().startswith("!language ") or text.lower().startswith("/lang "):
            parts = text.split(maxsplit=1)
            val = parts[1].strip() if len(parts) > 1 else ""
            if val.lower() in ("none", "off", "reset", "clear", "en", "default"):
                conversation_languages.pop(conversation_id, None)
                if conversation_id in sessions:
                    sessions[conversation_id].var.pop("user_language", None)
                await turn_context.send_activity("Language translation reset to default (English core).")
            elif val:
                lang_code = val.lower()
                conversation_languages[conversation_id] = lang_code
                if conversation_id in sessions:
                    sessions[conversation_id].var["user_language"] = lang_code
                await turn_context.send_activity(f"Language for this conversation set to: **{lang_code}**.")
            else:
                curr = conversation_languages.get(conversation_id) or "default (en)"
                await turn_context.send_activity(f"Current language: **{curr}**.")
            return

        if text.lower() == "!agents":
            p_client = await get_client(conversation_id)
            if not p_client:
                await turn_context.send_activity("No active agent is available. Set the agent credentials before listing agents.")
                return
            try:
                agents = await get_available_agents(p_client)
                if agents:
                    await turn_context.send_activity("Available agents:\n" + "\n".join(
                        f"- {agent['agent_name']} ({agent['uid']})" for agent in agents
                    ) + "\nUse `!agent <name or uid>` to load one, or "
                        "`!merge <name or uid>` to merge its capabilities into the current session.")
                else:
                    await turn_context.send_activity("No agents were returned for this account.")
            except Exception as e:
                await turn_context.send_activity(f"Could not list available agents: {e}")
            return

        if text.lower().startswith("!merge "):
            p_client = await get_client(conversation_id)
            if not p_client:
                await turn_context.send_activity("No active agent is available. Set the agent credentials before merging an agent.")
                return
            try:
                agents = await get_available_agents(p_client)
                selected_agent = resolve_agent(agents, text.split(maxsplit=1)[1])
                if not selected_agent:
                    await turn_context.send_activity("Agent not found. Use `!agents` to see available agents.")
                    return
                await merge_agent_capabilities(
                    p_client,
                    selected_agent["uid"],
                    host_url=os.environ.get("host_url"),
                    client_id=os.environ.get("client_id"),
                    client_secret=os.environ.get("client_secret"),
                    version=os.environ.get("version", None),
                )
                await turn_context.send_activity(
                    f"Capabilities from **{selected_agent['agent_name']}** merged into the current session."
                )
            except Exception as e:
                await turn_context.send_activity(f"Could not merge selected agent: {e}")
            return

        if text.lower().startswith("!agent "):
            p_client = await get_client(conversation_id)
            if not p_client:
                await turn_context.send_activity("No active agent is available. Set the agent credentials before selecting an agent.")
                return
            try:
                agents = await get_available_agents(p_client)
                selected_agent = resolve_agent(agents, text.split(maxsplit=1)[1])
                if not selected_agent:
                    await turn_context.send_activity("Agent not found. Use `!agents` to see available agents.")
                    return
                new_client = await AsyncPinionAIClient.create(
                    agent_id=selected_agent["uid"],
                    host_url=os.environ.get("host_url"),
                    client_id=os.environ.get("client_id"),
                    client_secret=os.environ.get("client_secret"),
                    version=os.environ.get("version", None),
                    url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params"),
                )
                if not new_client.chat_messages and new_client.var.get("agentStart"):
                    new_client.add_message_to_history("assistant", new_client.var["agentStart"])
                sessions[conversation_id] = new_client
                await retire_client(p_client)
                await turn_context.send_activity(
                    f"**{selected_agent['agent_name']}** loaded.\n\n{new_client.var.get('agentStart', '')}"
                )
            except Exception as e:
                await turn_context.send_activity(f"Could not load selected agent: {e}")
            return

        # 4. Process Message with PinionAI
        p_client = await get_client(conversation_id)
        if not p_client:
            await turn_context.send_activity("No agent is active in this conversation. Upload an `.aia` file or ensure environment variables are set.")
            return

        async with client_turn(p_client):
            try:
                p_client.add_message_to_history("user", text)
            
                # Resolve language: command override -> Teams activity locale -> environment -> agent var
                locale_lang = getattr(turn_context.activity, "locale", None)
                conv_lang = (
                    conversation_languages.get(conversation_id)
                    or locale_lang
                    or os.environ.get("LANGUAGE")
                    or os.environ.get("language")
                    or p_client.var.get("user_language")
                )

                # AI Processing
                response_text, response_file_type = await p_client.process_user_input(
                    text,
                    sender="user",
                    language=conv_lang,
                    url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params"),
                )
                await send_agent_response(turn_context, response_text, response_file_type)
                await p_client.update_pinion_session()
            
                # Handle follow-up intents
                while p_client.next_intent:
                    follow_up, follow_up_file_type = await p_client.process_user_input(
                        "",
                        sender="user",
                        language=conv_lang,
                        url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params"),
                    )
                    await send_agent_response(turn_context, follow_up, follow_up_file_type)
                    await p_client.update_pinion_session()
                 
            except PinionAIError as e:
                logger.error(f"PinionAI Error: {e}")
                await turn_context.send_activity(f"Agent Error: {e}")
            except Exception as e:
                logger.exception("Unexpected error during message processing")
                await turn_context.send_activity(f"An unexpected error occurred: {e}")

BOT = PinionAIBot()

async def messages(request: web.Request) -> web.Response:
    if "application/json" in request.content_type:
        body = await request.json()
    else:
        return web.Response(status=415)

    activity = Activity().deserialize(body)
    auth_header = request.headers.get("Authorization", "")

    response = await ADAPTER.process_activity(activity, auth_header, BOT.on_turn)
    if response:
        return web.json_response(data=response.body, status=response.status)
    return web.Response(status=201)

APP = web.Application()
APP.router.add_post("/api/messages", messages)

if __name__ == "__main__":
    try:
        web.run_app(APP, host="localhost", port=PORT)
    except Exception as error:
        raise error
