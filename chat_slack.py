"""Slack-based chat client for PinionAI using AsyncPinionAIClient.

Usage:
    Set SLACK_BOT_TOKEN and SLACK_APP_TOKEN in your environment.
    python chat_slack.py

This client uses slack_bolt (AsyncApp) and interacts via Slack messages.
It supports loading agents from uploaded .aia files.
"""
__lazy_modules__ = {
    "mimetypes",
    "re",
    "httpx",
    "pinionai.file_type_detection",
}

import asyncio
import logging
import mimetypes
import os
import re
from urllib.parse import urlsplit

import httpx
from dotenv import load_dotenv
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from agent_selection import (
    get_available_agents,
    merge_agent_capabilities,
    resolve_agent,
)
from pinionai import AsyncPinionAIClient
from pinionai.exceptions import PinionAIError
from pinionai.file_type_detection import decode_data_url, is_text_file_type

# Load environment variables
load_dotenv()

# Logging setup
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Slack configuration
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = os.environ.get("SLACK_APP_TOKEN")

if not SLACK_BOT_TOKEN or not SLACK_APP_TOKEN:
    logger.error("SLACK_BOT_TOKEN and SLACK_APP_TOKEN must be set in environment variables.")
    exit(1)

app = AsyncApp(token=SLACK_BOT_TOKEN)

# Session management: channel_id -> AsyncPinionAIClient
sessions = {}

# Channel language preferences: channel_id -> language_code (e.g. 'es', 'fr')
channel_languages: dict[str, str] = {}

# State management for private AIA files: channel_id -> { "file_content": ..., "awaiting_secret": True, "is_merge": False }
pending_agents = {}

async def send_agent_response(channel_id: str, say, content: str, file_type: str) -> None:
    """Send text normally and upload binary data-URL responses as Slack files."""
    file_type = file_type or "text/plain"
    if is_text_file_type(file_type) and file_type != "text/csv":
        await say(content)
        return

    if content.startswith(("http://", "https://")):
        await say(content)
        return

    file_bytes = (
        content.encode("utf-8")
        if file_type == "text/csv"
        else decode_data_url(content)
    )
    if file_bytes is None:
        await say(f"Received a {file_type} response that cannot be attached by this Slack adapter.")
        return

    extension = mimetypes.guess_extension(file_type) or ".bin"
    await app.client.files_upload_v2(
        channel=channel_id,
        content=file_bytes,
        filename=f"response{extension}",
        title=f"Agent response ({file_type})",
    )


def clean_slack_text(text: str) -> str:
    """
    Removes Slack-specific formatting like <mailto:alan@westcompass.com|alan@westcompass.com>
    and <https://example.com|example.com>.
    """
    if not text:
        return ""
    # 1. Handle mailto links: <mailto:email|email> -> email
    text = re.sub(r'<mailto:([^|>]+)(\|[^>]+)?>', r'\1', text)
    # 2. Handle general links: <http://url|label> -> http://url
    text = re.sub(r'<([^|>]+)(\|[^>]+)?>', r'\1', text)
    return text

async def get_client(channel_id: str) -> AsyncPinionAIClient:
    """Gets or initializes the PinionAI client for a given channel."""
    if channel_id in sessions:
        return sessions[channel_id]
    
    # Try to initialize from environment variables
    agent_id = os.environ.get("agent_id")
    host_url = os.environ.get("host_url")
    client_id = os.environ.get("client_id")
    client_secret = os.environ.get("client_secret")
    url_params = os.environ.get("URL_PARAMS") or os.environ.get("url_params")
    
    if agent_id and host_url and client_id and client_secret:
        try:
            logger.info(f"Initializing default agent for channel {channel_id}")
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
            
            sessions[channel_id] = client
            return client
        except Exception as e:
            logger.error(f"Failed to auto-initialize client for {channel_id}: {e}")
    
    return None

@app.command("/customer-login")
async def customer_login_command(ack, body, respond):
    """Direct users to the HTTPS sign-in UI instead of collecting passwords in Slack."""
    await ack()
    channel_id = body.get("channel_id", "")
    if not channel_id.startswith("D"):
        await respond("For privacy, customer sign-in is available only in a direct message with this bot.")
        return
    portal_url = os.environ.get("PINION_CUSTOMER_PORTAL_URL", "").strip()
    parsed_url = urlsplit(portal_url)
    if parsed_url.scheme != "https" or not parsed_url.netloc:
        await respond("Customer history is not configured. Contact the workspace administrator.")
        return
    await respond(
        f"Sign in with your phone or email in the customer portal to view and resume sessions: {portal_url}"
    )

@app.command("/end")
async def handle_end_command(ack, body, say):
    """Handles the /end slash command."""
    await ack()
    channel_id = body["channel_id"]
    if channel_id in sessions:
        await sessions[channel_id].end_grpc_chat_session()
        del sessions[channel_id]
        await say("Conversation ended and session cleared.")
    else:
        await say("No active session to end.")

@app.event("message")
async def handle_message_events(event, say):
    """Handles incoming messages and file uploads."""
    channel_id = event["channel"]
    user_id = event.get("user")
    raw_text = event.get("text", "").strip()
    text = clean_slack_text(raw_text)
    
    # Ignore bot messages to prevent loops
    if event.get("bot_id") or not user_id:
        return

    # 1. Handle Secret Key for private AIA files
    if channel_id in pending_agents and pending_agents[channel_id].get("awaiting_secret"):
        pending = pending_agents.pop(channel_id)
        try:
            if pending.get("is_merge"):
                await say("Decrypting and merging agent...")
                result_msg = await sessions[channel_id].add_agent_from_aia(
                    file_stream=pending["file_content"],
                    key_secret=text
                )
                if "Error" not in result_msg:
                    await say(f"Agent merged successfully: {result_msg}")
                else:
                    await say(f"Failed to merge agent: {result_msg}")
            else:
                await say("Decrypting and loading agent...")
                p_client, init_message = await AsyncPinionAIClient.create_from_stream(
                    file_stream=pending["file_content"],
                    host_url=os.environ.get("host_url"),
                    key_secret=text,
                    url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params")
                )
                if p_client:
                    sessions[channel_id] = p_client
                    greeting = p_client.var.get("agentStart", "Agent loaded successfully!")
                    await say(f"*{p_client.var.get('agentTitle', 'Agent')}* loaded.\n{greeting}")
                else:
                    await say(f"Failed to load agent: {init_message}")
        except Exception as e:
            logger.error(f"Error loading agent with secret: {e}")
            await say(f"Error loading agent: {e}")
        return

    # 2. Handle AIA File Uploads
    if "files" in event:
        for file in event["files"]:
            if file["name"].endswith(".aia"):
                file_url = file["url_private"]
                headers = {"Authorization": f"Bearer {SLACK_BOT_TOKEN}"}
                async with httpx.AsyncClient() as http_client:
                    try:
                        response = await http_client.get(file_url, headers=headers)
                        response.raise_for_status()
                        file_content = response.text
                        
                        if channel_id in sessions:
                            # Additive merge
                            result_msg = await sessions[channel_id].add_agent_from_aia(
                                file_stream=file_content
                            )
                            if result_msg == 'key_secret required for private version':
                                pending_agents[channel_id] = {
                                    "file_content": file_content,
                                    "awaiting_secret": True,
                                    "is_merge": True
                                }
                                await say("This AIA file is private and requires a secret key to merge. Please reply with the key.")
                                return
                            elif "Error" not in result_msg:
                                await say(f"Agent merged successfully: {result_msg}")
                                return
                            else:
                                await say(f"Could not merge agent: {result_msg}")
                        else:
                            # Load new session
                            p_client, init_message = await AsyncPinionAIClient.create_from_stream(
                                file_stream=file_content,
                                host_url=os.environ.get("host_url"),
                                url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params")
                            )
                            
                            if init_message == 'key_secret required for private version':
                                pending_agents[channel_id] = {
                                    "file_content": file_content,
                                    "awaiting_secret": True,
                                    "is_merge": False
                                }
                                await say("This AIA file is private and requires a secret key. Please reply with the key.")
                                return
                            elif p_client:
                                sessions[channel_id] = p_client
                                greeting = p_client.var.get("agentStart", "Agent loaded successfully!")
                                await say(f"*{p_client.var.get('agentTitle', 'Agent')}* loaded from file.\n{greeting}")
                                return
                            else:
                                await say(f"Could not load agent: {init_message}")
                    except Exception as e:
                        logger.error(f"Error downloading/processing AIA file: {e}")
                        await say(f"Error processing AIA file: {e}")
                return

    if not text:
        return

    # 3. Handle Commands
    if text.lower() in ["/end", "!end"]:
        channel_languages.pop(channel_id, None)
        if channel_id in sessions:
            await sessions[channel_id].end_grpc_chat_session()
            del sessions[channel_id]
            await say("Conversation ended and session cleared.")
        else:
            await say("No active session to end.")
        return

    if text.lower() in ["!lang", "!language", "/lang"]:
        curr = (
            channel_languages.get(channel_id)
            or os.environ.get("LANGUAGE")
            or os.environ.get("language")
            or (sessions[channel_id].var.get("user_language") if channel_id in sessions else None)
            or "default (en)"
        )
        await say(f"Current language for this channel: `{curr}`.")
        return

    if text.lower().startswith("!lang ") or text.lower().startswith("!language ") or text.lower().startswith("/lang "):
        parts = text.split(maxsplit=1)
        val = parts[1].strip() if len(parts) > 1 else ""
        if val.lower() in ("none", "off", "reset", "clear", "en", "default"):
            channel_languages.pop(channel_id, None)
            if channel_id in sessions:
                sessions[channel_id].var.pop("user_language", None)
            await say("Language translation reset to default (English core).")
        elif val:
            lang_code = val.lower()
            channel_languages[channel_id] = lang_code
            if channel_id in sessions:
                sessions[channel_id].var["user_language"] = lang_code
            await say(f"Language for this channel set to: `{lang_code}`.")
        else:
            curr = channel_languages.get(channel_id) or "default (en)"
            await say(f"Current language: `{curr}`.")
        return

    if text.lower() == "!agents":
        p_client = await get_client(channel_id)
        if not p_client:
            await say("No active agent is available. Set the agent credentials before listing agents.")
            return
        try:
            agents = await get_available_agents(p_client)
            if agents:
                await say("Available agents:\n" + "\n".join(
                    f"- {agent['agent_name']} (`{agent['uid']}`)" for agent in agents
                ) + "\nUse `!agent <name or uid>` to load one, or "
                    "`!merge <name or uid>` to merge its capabilities into the current session.")
            else:
                await say("No agents were returned for this account.")
        except Exception as e:
            await say(f"Could not list available agents: {e}")
        return

    if text.lower().startswith("!merge "):
        p_client = await get_client(channel_id)
        if not p_client:
            await say("No active agent is available. Set the agent credentials before merging an agent.")
            return
        try:
            agents = await get_available_agents(p_client)
            selected_agent = resolve_agent(agents, text.split(maxsplit=1)[1])
            if not selected_agent:
                await say("Agent not found. Use `!agents` to see available agents.")
                return
            await merge_agent_capabilities(
                p_client,
                selected_agent["uid"],
                host_url=os.environ.get("host_url"),
                client_id=os.environ.get("client_id"),
                client_secret=os.environ.get("client_secret"),
                version=os.environ.get("version", None),
            )
            await say(
                f"Capabilities from *{selected_agent['agent_name']}* merged into the current session."
            )
        except Exception as e:
            await say(f"Could not merge selected agent: {e}")
        return

    if text.lower().startswith("!agent "):
        p_client = await get_client(channel_id)
        if not p_client:
            await say("No active agent is available. Set the agent credentials before selecting an agent.")
            return
        try:
            agents = await get_available_agents(p_client)
            selected_agent = resolve_agent(agents, text.split(maxsplit=1)[1])
            if not selected_agent:
                await say("Agent not found. Use `!agents` to see available agents.")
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
            sessions[channel_id] = new_client
            try:
                await p_client.close()
            except Exception as e:
                logger.warning(f"Could not close previous client for {channel_id}: {e}")
            await say(f"Loaded *{selected_agent['agent_name']}*.\n{new_client.var.get('agentStart', '')}")
        except Exception as e:
            await say(f"Could not load selected agent: {e}")
        return

    # 4. Process Message with PinionAI
    p_client = await get_client(channel_id)
    if not p_client:
        await say("No agent is active in this channel. Upload an `.aia` file or ensure environment variables are set.")
        return

    try:
        p_client.add_message_to_history("user", text)
        
        # In Slack, we don't have a 'spinner', so we can optionally send a 'typing' indicator or just wait.
        # Socket Mode doesn't support easy typing indicators via this API, so we just process.
        channel_lang = (
            channel_languages.get(channel_id)
            or os.environ.get("LANGUAGE")
            or os.environ.get("language")
            or p_client.var.get("user_language")
        )
        
        # AI Processing
        response_text, response_file_type = await p_client.process_user_input(
            text,
            sender="user",
            language=channel_lang,
            url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params"),
        )
        await send_agent_response(channel_id, say, response_text, response_file_type)
        await p_client.update_pinion_session()
        
        # Handle follow-up intents
        while p_client.next_intent:
            follow_up, follow_up_file_type = await p_client.process_user_input(
                "",
                sender="user",
                language=channel_lang,
                url_params=os.environ.get("URL_PARAMS") or os.environ.get("url_params"),
            )
            await send_agent_response(channel_id, say, follow_up, follow_up_file_type)
            await p_client.update_pinion_session()
             
        # Note: gRPC live transfer is not fully implemented here as it would require
        # a long-running background task per channel to listen for gRPC updates
        # and push them to Slack.
             
    except PinionAIError as e:
        logger.error(f"PinionAI Error: {e}")
        await say(f"Agent Error: {e}")
    except Exception as e:
        logger.exception("Unexpected error during message processing")
        await say(f"An unexpected error occurred: {e}")

async def main():
    logger.info("Starting PinionAI Slack Bot in Socket Mode...")
    handler = AsyncSocketModeHandler(app, SLACK_APP_TOKEN)
    await handler.start_async()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")
