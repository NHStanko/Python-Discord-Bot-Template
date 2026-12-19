"""AI-powered Discord context-menu reactions."""

import asyncio
import json
import os
import random
import tempfile
from contextlib import closing
from pathlib import Path

import discord
from google.genai import types

from helpers.ai import load_ai_helper_from_config
from helpers.discord_context import add_message_context, extract_message_content
from helpers.forsen_playwright import (
    IMAGE_EXTENSIONS,
    VIDEO_EXTENSIONS,
    capture_website_screenshot_async,
    extract_local_video_frame,
    find_reddit_url,
    find_website_url,
    find_youtube_url,
    load_reactions_manifest,
    parse_reddit_post_text,
    render_desktop_discord_async,
    render_desktop_image_async,
    render_desktop_reddit_async,
    render_youtube_playwright_async,
    resolve_reaction_image,
    roll_reaction_candidates,
)
from helpers.forsen_reacts import (
    extract_youtube_frame_and_meta,
    sample_recommended_videos,
)
from helpers.image_gen import create_twitch_chat_image
from helpers.media import MediaBusy, finish_thread, media_job
from helpers.prompts import load_prompt, load_prompt_json, render_prompt
from helpers.reddit import get_reddit_post
from helpers.twitch_chat import (
    apply_subscriber_badges,
    format_deleted_messages,
    load_emote_map,
    load_loyalty_badges,
    sanitize_bajs_chat_data,
)

AI_CONTEXT_MENUS = {}


def ai_context_menu(name):
    def wrapper(func):
        AI_CONTEXT_MENUS[name] = {
            "callback": func,
            "type": discord.AppCommandType.message,
        }
        return func

    return wrapper


@ai_context_menu(name="xQc Explains")
async def xqc_explains(
    interaction: discord.Interaction, message: discord.Message
) -> None:
    """
    Generate an explanation in xQc's style for the given message content.

    Parameters:
    - interaction: The interaction that triggered this command
    - message: The message being acted upon
    """
    # Notify the user that we're processing
    await interaction.response.defer(ephemeral=True, thinking=True)

    # Get the logger from the bot
    logger = interaction.client.logger
    logger.info(
        f"Processing xQc Explains request for message ID: {message.id} from user: {interaction.user.name}"
    )

    # Extract content from message
    (
        content_text,
        image_path,
        title,
        description,
        url,
        temp_files,
    ) = await extract_message_content(message, interaction, logger, interaction.client)

    try:
        # Load the AI helper
        ai_helper = load_ai_helper_from_config(interaction.client, logger=logger)
        if not ai_helper:
            logger.error("Failed to initialize AI helper")
            await interaction.followup.send(
                "Failed to initialize AI helper. Check your API key configuration.",
                ephemeral=True,
            )
            return

        # Prepare the prompt
        prompt = content_text
        if title:
            prompt = f"Title: {title}\n{prompt}"
        if description:
            prompt = f"{prompt}\nDescription: {description}"
        if url:
            prompt = f"{prompt}\nURL: {url}"

        # Add placeholder text if the prompt is empty to prevent API errors
        if not prompt.strip() and image_path:
            prompt = "Please explain this image."

        prompt, image_path = await add_message_context(
            message, prompt, image_path, temp_files, interaction.client, logger
        )

        logger.info("Final prompt prepared (%s characters)", len(prompt))

        # Keep the persona and safety instructions in a reviewed resource file.
        system_prompt = load_prompt("xqc_explains.txt")

        # Generate the AI response with web search enabled
        response, error = await ai_helper.generate_content(
            prompt=prompt,
            image_path=image_path,
            system_prompt=system_prompt,
            thinking_level="medium",
            enable_web_search=True,  # Enable web search for latest information
        )

        if error or not response:
            logger.error(error or "AI response was empty or null")
            await interaction.followup.send(
                error or "Someone tell Nick there is a problem with the AI",
                ephemeral=True,
            )
            return

        # Create and send the embed
        embed = discord.Embed(
            description=response,
            color=0x2196F3,  # Blue color that matches xQc's branding
        )

        embed.set_author(
            name="xQc",
            icon_url="https://pbs.twimg.com/profile_images/1948335986007474176/diqK-2Jj_400x400.jpg",
        )

        await message.reply(embed=embed)
        await interaction.followup.send(
            "Explanation generated successfully!", ephemeral=True
        )

    except Exception as e:
        logger.exception(f"Error generating xQc explanation: {str(e)}")
        await interaction.followup.send(
            "An error occurred while generating the explanation. Please try again later.",
            ephemeral=True,
        )
    finally:
        # Clean up all temporary files we've created
        for temp_file in temp_files:
            if temp_file and os.path.exists(temp_file):
                try:
                    logger.info(f"Cleaning up temporary file: {temp_file}")
                    await asyncio.to_thread(os.remove, temp_file)
                except Exception as e:
                    logger.error(f"Error cleaning up temporary file {temp_file}: {e}")


@ai_context_menu(name="Bajs React")
async def test_ai(interaction: discord.Interaction, message: discord.Message) -> None:
    """
    Generate a simulated Twitch chat response based on the message content using Gemini AI.

    Parameters:
    - interaction: The interaction that triggered this command.
    - message: The message being acted upon.
    """
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        with media_job():
            await _render_bajs_reaction(interaction, message)
    except MediaBusy as exc:
        await interaction.followup.send(str(exc), ephemeral=True)


async def _render_bajs_reaction(interaction, message):

    # Get the logger from the bot
    logger = interaction.client.logger
    logger.info(
        f"Processing TwitchChat AI request for message ID: {message.id} from user: {interaction.user.name}"
    )

    # Load the AI helper
    ai_helper = load_ai_helper_from_config(interaction.client, logger=logger)
    if not ai_helper:
        logger.error("Failed to initialize AI helper")
        await interaction.followup.send(
            "Failed to initialize AI helper. Check your API key configuration.",
            ephemeral=True,
        )
        return

    # Initialize variables
    (
        content_text,
        image_path,
        title,
        description,
        url,
        temp_files,
    ) = await extract_message_content(message, interaction, logger, interaction.client)

    try:
        # Prepare the prompt
        prompt = content_text
        if title:
            prompt = f"Title: {title}\n{prompt}"
        if description:
            prompt = f"{prompt}\nDescription: {description}"
        if url:
            prompt = f"{prompt}\nURL: {url}"

        # Add placeholder text if the prompt is empty to prevent API errors
        if image_path and (
            (url and not title and not description) or not prompt.strip()
        ):
            prompt = "Please respond to this image."

        prompt, image_path = await add_message_context(
            message, prompt, image_path, temp_files, interaction.client, logger
        )

        logger.info("Final prompt prepared (%s characters)", len(prompt))

        emote_dict = load_prompt_json("bajs_emote_weights.json")
        if not isinstance(emote_dict, dict):
            raise ValueError("Bajs emote weights must be a JSON object")

        optional_rules = []
        if random.random() < 0.25:
            optional_rules.append(
                "You have an xQc fan, also known as a juicer, in the chat."
            )
        if random.random() < 0.50:
            optional_rules.append(
                "Some user will just spam ?????? when they do not know what is going on."
            )
        if random.random() < 0.25:
            optional_rules.append(
                "You can have a user who is a stan for a specific streamer; they only use that streamer's emotes."
            )
        if random.random() < 0.25:
            optional_rules.append(
                "You should have one user with the username flickerfireheart; they are a baj and juicer and should not say offensive things."
            )
        optional_rules_text = (
            "\n".join(optional_rules) or "No extra chatter constraints apply."
        )
        system_prompt = render_prompt(
            "bajs_react.txt",
            OPTIONAL_RULES=optional_rules_text,
            EMOTE_WEIGHTS_JSON=json.dumps(
                emote_dict, ensure_ascii=False, sort_keys=True, indent=2
            ),
        )

        # Define the response schema
        response_schema = types.Schema(
            type=types.Type.OBJECT,
            required=["chats", "explanation"],
            properties={
                "explanation": types.Schema(
                    type=types.Type.STRING,
                    description="A brief explanation of what was observed in the content and how the AI plans to respond, 200 words max",
                ),
                "chats": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(
                        type=types.Type.OBJECT,
                        required=["username", "message"],
                        properties={
                            "username": types.Schema(
                                type=types.Type.STRING,
                            ),
                            "message": types.Schema(
                                type=types.Type.STRING,
                            ),
                            "deleted_original": types.Schema(
                                type=types.Type.STRING,
                                description="Original text of a message deleted by a moderator; only for moderated chat entries",
                            ),
                        },
                    ),
                ),
                "deleted_count": types.Schema(
                    type=types.Type.INTEGER,
                    description="Number of chat entries replaced by the exact moderation placeholder",
                ),
            },
        )

        logger.info("Loading emotes from emotes.json")
        emote_map = await asyncio.to_thread(load_emote_map)
        logger.info(f"Loaded {len(emote_map)} emotes")

        # Now that we have the emotes loaded, we can generate the AI response with emote awareness
        available_emotes = list(emote_map.keys())

        # Generate AI response fully asynchronously
        logger.info("Generating AI response with emote awareness asynchronously...")
        response, error = await ai_helper.generate_content(
            prompt=prompt,
            image_path=image_path,
            system_prompt=system_prompt,
            response_mime_type="application/json",
            response_schema=response_schema,
            available_emotes=available_emotes,
            thinking_level="medium",
        )

        if error or not response:
            logger.error(error or "AI response was empty or null")
            await interaction.followup.send(
                error or "Tell Nick there is a problem with the AI", ephemeral=True
            )
            return

        # Parse the JSON response
        try:
            logger.info("Parsing JSON response")

            # Check if response is wrapped in markdown code blocks (```json...```)
            cleaned_response = response
            if "```json" in response:
                # Extract just the JSON part from the markdown code block
                # This regex finds content between ```json and ``` markers
                import re

                json_match = re.search(r"```json\n(.*?)```", response, re.DOTALL)
                if json_match:
                    cleaned_response = json_match.group(1)
                else:
                    # Fallback: just remove the prefix and assume the rest is JSON
                    cleaned_response = response.split("```json\n", 1)[1].rsplit(
                        "```", 1
                    )[0]
                logger.info("Extracted JSON from markdown code block")

            # Handle cases where there might be text before the JSON
            if not cleaned_response.strip().startswith("{"):
                possible_json_start = cleaned_response.find("{")
                if possible_json_start != -1:
                    cleaned_response = cleaned_response[possible_json_start:]
                    logger.info("Trimmed text before JSON object")

            chat_data = sanitize_bajs_chat_data(json.loads(cleaned_response))

            # Log the explanation if available
            if "explanation" in chat_data:
                logger.debug(
                    "AI explanation generated (%s characters)",
                    len(chat_data["explanation"]),
                )

            # Get the chats and randomize their order
            chats = chat_data.get("chats", [])

            # Assign subscriber badges to roughly half of the chatters
            badge_pool = await asyncio.to_thread(load_loyalty_badges)
            assigned_badges = apply_subscriber_badges(chats, badge_pool)
            if assigned_badges:
                logger.info(f"Assigned subscriber badges to {assigned_badges} chatters")

            random.shuffle(chats)

            # Generate the image with chat and emotes
            logger.info("Generating Twitch chat image")

            def render():
                path = create_twitch_chat_image(chat_data, emote_map=emote_map, line_spacing=5)
                if path:
                    temp_files.append(path)
                return path

            result_image_path = await finish_thread(render)
            if result_image_path:
                with closing(discord.File(result_image_path)) as result_file:
                    await message.reply(file=result_file)
            else:
                logger.error("Failed to generate Twitch chat image")
                await interaction.followup.send(
                    "Failed to generate the Twitch chat image.", ephemeral=True
                )

            deletion_summary = format_deleted_messages(chats)
            await interaction.followup.send(
                "Twitch chat simulation generated successfully!\n"
                f"Description: {chat_data['explanation']}\n"
                f"Messages deleted by moderator: {chat_data['deleted_count']}"
                + (f"\n{deletion_summary}" if deletion_summary else ""),
                ephemeral=True,
            )

        except json.JSONDecodeError as e:
            # Do not expose the model's invalid payload; it can contain unsafe text.
            logger.error(f"JSON decode error: {e}")
            logger.error("AI returned invalid JSON (%s characters)", len(response))
            await interaction.followup.send(
                "The AI returned an improperly formatted response. Please try again.",
                ephemeral=True,
            )

    except Exception as e:
        logger.exception(f"Error processing emotes or generating image: {str(e)}")
        await interaction.followup.send(
            "Someone tell Nick there is a problem with my AI", ephemeral=True
        )
    finally:
        # Clean up all temporary files we've created
        for temp_file in temp_files:
            if temp_file and os.path.exists(temp_file):
                try:
                    logger.info(f"Cleaning up temporary file: {temp_file}")
                    await asyncio.to_thread(os.remove, temp_file)
                except Exception as e:
                    logger.error(f"Error cleaning up temporary file {temp_file}: {e}")


async def _select_forsen_reaction_id(
    *,
    ai_helper,
    prompt_text: str,
    image_path: str | None,
    reactions: list[dict[str, str]],
    logger,
) -> tuple[str | None, str, int]:
    """Use Gemini to pick the best Forsen reaction ID from the manifest."""
    if not reactions:
        return None, "No reaction manifest configured.", 0
    if len(reactions) == 1:
        return reactions[0]["id"], "Only one reaction configured.", 1

    candidates = roll_reaction_candidates(reactions)
    manifest_summary = [
        {"id": r["id"], "description": r["description"]} for r in candidates
    ]
    system_prompt = render_prompt(
        "forsen_reacts.txt",
        REACTIONS_JSON=json.dumps(manifest_summary, ensure_ascii=False, indent=2),
    )
    response_schema = types.Schema(
        type=types.Type.OBJECT,
        required=["reaction_id", "reason"],
        properties={
            "reaction_id": types.Schema(
                type=types.Type.STRING,
                description="Exact ID of the chosen Forsen reaction from the manifest",
            ),
            "reason": types.Schema(
                type=types.Type.STRING,
                description="Brief 1-2 sentence explanation for why this reaction fits",
            ),
        },
    )

    response, error = await ai_helper.generate_content(
        prompt=prompt_text or "React to this content.",
        image_path=image_path,
        system_prompt=system_prompt,
        response_mime_type="application/json",
        response_schema=response_schema,
    )
    if error or not response:
        logger.warning("Forsen Reacts AI selection failed (%s); falling back.", error)
        return None, "AI selection failed; fell back to a random reaction.", len(candidates)

    cleaned = response.strip()
    if "```json" in cleaned:
        cleaned = cleaned.split("```json", 1)[1].rsplit("```", 1)[0].strip()
    elif not cleaned.startswith("{"):
        idx = cleaned.find("{")
        if idx != -1:
            cleaned = cleaned[idx:]

    try:
        parsed = json.loads(cleaned)
        return parsed.get("reaction_id"), parsed.get("reason") or "", len(candidates)
    except json.JSONDecodeError:
        logger.warning("Forsen Reacts AI returned invalid JSON; falling back.")
        return None, "AI returned invalid JSON; fell back to a random reaction.", len(candidates)


def _get_effective_message_payload(message: discord.Message):
    """Unwrap Discord forwarded messages (message_snapshots) when top-level fields are empty."""
    content = message.content or ""
    clean_content = getattr(message, "clean_content", None) or content
    attachments = list(message.attachments or [])
    embeds = list(message.embeds or [])

    if not content.strip() and not attachments and not embeds:
        snapshots = getattr(message, "message_snapshots", None) or []
        if snapshots:
            snap = snapshots[0]
            content = getattr(snap, "content", None) or ""
            clean_content = getattr(snap, "clean_content", None) or content
            attachments = list(getattr(snap, "attachments", None) or [])
            embeds = list(getattr(snap, "embeds", None) or [])

    return content, clean_content, attachments, embeds


@ai_context_menu(name="Forsen Reacts")
async def forsen_reacts(
    interaction: discord.Interaction, message: discord.Message
) -> None:
    """Generate a Forsen stream reaction image for a YouTube link, video, image, or message."""
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        with media_job():
            await _forsen_reacts(interaction, message)
    except MediaBusy as exc:
        await interaction.followup.send(str(exc), ephemeral=True)


async def _forsen_reacts(interaction, message):

    logger = interaction.client.logger
    logger.info(
        f"Processing Forsen Reacts request for message ID: {message.id} from user: {interaction.user.name}"
    )

    temp_files: list[str] = []
    try:
        reactions = load_reactions_manifest()
        if not reactions:
            await interaction.followup.send(
                "No Forsen reaction images are configured in `assets/forsen_reacts/reactions/`.",
                ephemeral=True,
            )
            return

        ai_helper = load_ai_helper_from_config(interaction.client, logger=logger)
        if len(reactions) > 1 and not ai_helper:
            logger.error("Failed to initialize AI helper for Forsen Reacts")
            await interaction.followup.send(
                "Failed to initialize AI helper. Check your API key configuration.",
                ephemeral=True,
            )
            return

        msg_content, msg_clean_content, msg_attachments, msg_embeds = (
            _get_effective_message_payload(message)
        )

        # 1. Detect YouTube URL or Discord video attachment first
        yt_url = find_youtube_url(msg_content)
        if not yt_url and msg_embeds:
            for embed in msg_embeds:
                yt_url = find_youtube_url(embed.url or "")
                if yt_url:
                    break

        video_attachment = next(
            (
                a
                for a in msg_attachments
                if a.filename.lower().endswith(VIDEO_EXTENSIONS)
            ),
            None,
        )

        # Prepare temp output PNG path
        out_fd, out_png_str = tempfile.mkstemp(prefix="forsen_react_", suffix=".png")
        os.close(out_fd)
        out_png_path = Path(out_png_str)
        temp_files.append(out_png_str)

        if yt_url:
            frame_fd, frame_str = tempfile.mkstemp(prefix="forsen_yt_frame_", suffix=".jpg")
            os.close(frame_fd)
            temp_files.append(frame_str)

            yt_info = await finish_thread(
                extract_youtube_frame_and_meta, yt_url, Path(frame_str)
            )
            ai_prompt = f"YouTube video: {yt_info.title}\nChannel: {yt_info.channel}"
            if msg_content and msg_content.strip() != yt_url:
                ai_prompt = f"{ai_prompt}\nUser comment: {msg_content}"

            chosen_id, reason, pool_size = await _select_forsen_reaction_id(
                ai_helper=ai_helper,
                prompt_text=ai_prompt,
                image_path=frame_str,
                reactions=reactions,
                logger=logger,
            )
            reaction_path = resolve_reaction_image(chosen_id)
            recs = sample_recommended_videos(5, exclude_id=yt_info.video_id)
            await render_youtube_playwright_async(
                video_frame_path=yt_info.frame_path,
                video_title=yt_info.title,
                channel_name=yt_info.channel,
                reaction_image_path=reaction_path,
                output_path=out_png_path,
                recommended_videos=recs,
                timestamp=yt_info.timestamp,
                duration=yt_info.duration,
                show_scrubber=True,
            )

        elif video_attachment is not None:
            if video_attachment.size and video_attachment.size > 50 * 1024 * 1024:
                await interaction.followup.send(
                    "That video attachment is too large (max 50 MB).", ephemeral=True
                )
                return

            vid_suffix = Path(video_attachment.filename).suffix or ".mp4"
            vid_fd, vid_str = tempfile.mkstemp(prefix="forsen_vid_", suffix=vid_suffix)
            os.close(vid_fd)
            temp_files.append(vid_str)
            await video_attachment.save(vid_str)

            frame_fd, frame_str = tempfile.mkstemp(prefix="forsen_vid_frame_", suffix=".jpg")
            os.close(frame_fd)
            temp_files.append(frame_str)

            frame_path, ts, duration = await finish_thread(
                extract_local_video_frame, Path(vid_str), Path(frame_str)
            )
            video_title = (
                msg_content.strip()
                or Path(video_attachment.filename).stem.replace("_", " ")
            )
            channel_name = getattr(message.author, "display_name", None) or message.author.name
            ai_prompt = f"Video: {video_title}\nPosted by: {channel_name}"

            chosen_id, reason, pool_size = await _select_forsen_reaction_id(
                ai_helper=ai_helper,
                prompt_text=ai_prompt,
                image_path=str(frame_path),
                reactions=reactions,
                logger=logger,
            )
            reaction_path = resolve_reaction_image(chosen_id)
            recs = sample_recommended_videos(5)
            await render_youtube_playwright_async(
                video_frame_path=frame_path,
                video_title=video_title,
                channel_name=channel_name,
                reaction_image_path=reaction_path,
                output_path=out_png_path,
                recommended_videos=recs,
                timestamp=ts,
                duration=duration,
                show_scrubber=duration > 0,
            )

        else:
            # Check for a direct image attachment first
            first_img_att = next(
                (
                    a
                    for a in msg_attachments
                    if a.filename.lower().endswith(IMAGE_EXTENSIONS)
                ),
                None,
            )

            # Check for a Reddit URL first (rendered via Shreddit template to avoid CAPTCHA)
            reddit_url = None
            if first_img_att is None:
                reddit_url = find_reddit_url(msg_content)
                if not reddit_url and msg_embeds:
                    for emb in msg_embeds:
                        reddit_url = find_reddit_url(emb.url or "")
                        if reddit_url:
                            break

            # Check for a public website URL (non-YouTube, non-Reddit, non-direct-media)
            website_url = None
            if first_img_att is None and reddit_url is None:
                website_url = find_website_url(msg_content)
                if not website_url and msg_embeds:
                    for emb in msg_embeds:
                        website_url = find_website_url(emb.url or "")
                        if website_url:
                            break

            # Try live website screenshot in Chrome if we have a public website URL
            web_shot: tuple[Path, str] | None = None
            if website_url:
                web_fd, web_str = tempfile.mkstemp(
                    prefix="forsen_web_", suffix=".png"
                )
                os.close(web_fd)
                temp_files.append(web_str)
                web_shot = await capture_website_screenshot_async(
                    website_url, Path(web_str)
                )

            if reddit_url is not None:
                reddit_content = ""
                reddit_image_url = None
                try:
                    reddit_data = await get_reddit_post(reddit_url, interaction.client)
                    if reddit_data:
                        reddit_content, reddit_image_url = reddit_data
                except Exception as exc:
                    logger.warning(f"Failed to fetch Reddit post via API: {exc}")

                first_embed = msg_embeds[0] if msg_embeds else None
                meta = parse_reddit_post_text(reddit_content, reddit_url)
                if not reddit_content and first_embed is not None:
                    if first_embed.title:
                        meta["title"] = first_embed.title
                    if first_embed.description:
                        meta["body"] = first_embed.description
                    if first_embed.author and first_embed.author.name:
                        meta["author"] = first_embed.author.name

                if not reddit_image_url and first_embed is not None:
                    if first_embed.image and first_embed.image.url:
                        reddit_image_url = first_embed.image.url
                    elif first_embed.thumbnail and first_embed.thumbnail.url:
                        reddit_image_url = first_embed.thumbnail.url

                reddit_img_path: Path | None = None
                if reddit_image_url and ai_helper:
                    try:
                        dl_path = await ai_helper.download_image(reddit_image_url)
                        if dl_path:
                            temp_files.append(dl_path)
                            reddit_img_path = Path(dl_path)
                    except Exception as exc:
                        logger.warning(f"Failed to download Reddit image: {exc}")

                ai_prompt = (
                    f"Reddit post in {meta['subreddit']} by {meta['author']}\n"
                    f"Title: {meta['title']}"
                )
                if meta["body"]:
                    ai_prompt = f"{ai_prompt}\nBody: {meta['body']}"
                if msg_content and msg_content.strip() != reddit_url:
                    ai_prompt = f"{ai_prompt}\nUser comment: {msg_content}"

                chosen_id, reason, pool_size = await _select_forsen_reaction_id(
                    ai_helper=ai_helper,
                    prompt_text=ai_prompt,
                    image_path=str(reddit_img_path) if reddit_img_path else None,
                    reactions=reactions,
                    logger=logger,
                )
                reaction_path = resolve_reaction_image(chosen_id)
                await render_desktop_reddit_async(
                    post_title=meta["title"],
                    subreddit=meta["subreddit"],
                    author=meta["author"],
                    post_url=reddit_url,
                    reaction_image_path=reaction_path,
                    output_path=out_png_path,
                    upvotes=meta["upvotes"],
                    comments=meta["comments"],
                    body_text=meta["body"],
                    image_path=reddit_img_path,
                )
            elif web_shot is not None:
                web_shot_path, page_title = web_shot
                ai_prompt = f"Webpage: {page_title}\nURL: {website_url}"
                if msg_content and msg_content.strip() != website_url:
                    ai_prompt = f"{ai_prompt}\nUser comment: {msg_content}"

                chosen_id, reason, pool_size = await _select_forsen_reaction_id(
                    ai_helper=ai_helper,
                    prompt_text=ai_prompt,
                    image_path=str(web_shot_path),
                    reactions=reactions,
                    logger=logger,
                )
                reaction_path = resolve_reaction_image(chosen_id)
                await render_desktop_image_async(
                    image_path=web_shot_path,
                    reaction_image_path=reaction_path,
                    output_path=out_png_path,
                    tab_title=page_title,
                    image_url=website_url,
                    is_webpage=True,
                )
            else:
                from types import SimpleNamespace

                extract_target = (
                    message
                    if (
                        (message.content or "") == msg_content
                        and list(message.attachments or []) == msg_attachments
                        and list(message.embeds or []) == msg_embeds
                    )
                    else SimpleNamespace(
                        content=msg_content,
                        attachments=msg_attachments,
                        embeds=msg_embeds,
                    )
                )
                (
                    content_text,
                    image_path,
                    title,
                    description,
                    url,
                    extracted_temp_files,
                ) = await extract_message_content(
                    extract_target, interaction, logger, interaction.client
                )
                temp_files.extend(extracted_temp_files)

                # Extract full rich embed metadata if present
                first_embed = msg_embeds[0] if msg_embeds else None
                has_rich_embed = bool(
                    first_embed
                    and (
                        first_embed.title
                        or first_embed.description
                        or (first_embed.author and first_embed.author.name)
                        or first_embed.fields
                    )
                )

                ai_prompt = content_text
                if title:
                    ai_prompt = f"Title: {title}\n{ai_prompt}"
                if description:
                    ai_prompt = f"{ai_prompt}\nDescription: {description}"
                if first_embed and first_embed.author and first_embed.author.name:
                    ai_prompt = f"Author: {first_embed.author.name}\n{ai_prompt}"
                if url:
                    ai_prompt = f"{ai_prompt}\nURL: {url}"
                if not ai_prompt.strip() and image_path:
                    ai_prompt = "React to this image."

                chosen_id, reason, pool_size = await _select_forsen_reaction_id(
                    ai_helper=ai_helper,
                    prompt_text=ai_prompt,
                    image_path=image_path,
                    reactions=reactions,
                    logger=logger,
                )
                reaction_path = resolve_reaction_image(chosen_id)

                # Pure image (attachment or image-only embed) -> Chrome image viewer
                if image_path and (first_img_att is not None or not has_rich_embed):
                    tab_title = (
                        first_img_att.filename
                        if first_img_att
                        else (title or Path(image_path).name)
                    )
                    display_url = (
                        first_img_att.url
                        if first_img_att
                        else (url or f"cdn.discordapp.com/attachments/{tab_title}")
                    )
                    await render_desktop_image_async(
                        image_path=Path(image_path),
                        reaction_image_path=reaction_path,
                        output_path=out_png_path,
                        tab_title=tab_title,
                        image_url=display_url,
                        is_webpage=False,
                    )
                else:
                    # Discord message + optional rich embed screenshot inside Chrome
                    avatar_path: Path | None = None
                    try:
                        avatar_asset = getattr(message.author, "display_avatar", None)
                        if avatar_asset is not None:
                            av_fd, av_str = tempfile.mkstemp(
                                prefix="forsen_avatar_", suffix=".png"
                            )
                            os.close(av_fd)
                            temp_files.append(av_str)
                            await avatar_asset.with_size(128).save(av_str)
                            avatar_path = Path(av_str)
                    except Exception:
                        avatar_path = None

                    author_name = (
                        getattr(message.author, "display_name", None)
                        or message.author.name
                    )
                    author_color = "#f2f3f5"
                    color_obj = getattr(message.author, "color", None)
                    if color_obj and getattr(color_obj, "value", 0):
                        author_color = f"#{color_obj.value:06x}"

                    channel_name = (
                        getattr(message.channel, "name", None) or "direct-message"
                    )
                    created_at = getattr(message, "created_at", None)
                    timestamp_str = (
                        created_at.strftime("Today at %-I:%M %p")
                        if created_at
                        else "Today at 7:35 PM"
                    )

                    reply_author = None
                    reply_snippet = None
                    ref = getattr(message, "reference", None)
                    resolved = getattr(ref, "resolved", None) if ref else None
                    if isinstance(resolved, discord.Message):
                        reply_author = (
                            getattr(resolved.author, "display_name", None)
                            or resolved.author.name
                        )
                        reply_snippet = (resolved.content or "[attachment]")[:100]

                    embed_author = None
                    embed_author_icon_path: Path | None = None
                    embed_color = "#5865f2"
                    embed_fields: list[tuple[str, str]] = []
                    embed_image_path = Path(image_path) if image_path else None

                    if first_embed is not None:
                        if first_embed.author and first_embed.author.name:
                            embed_author = first_embed.author.name
                            if first_embed.author.icon_url and ai_helper:
                                try:
                                    icon_str = await ai_helper.download_image(
                                        first_embed.author.icon_url
                                    )
                                    if icon_str:
                                        temp_files.append(icon_str)
                                        embed_author_icon_path = Path(icon_str)
                                except Exception:
                                    embed_author_icon_path = None
                        if first_embed.color and getattr(first_embed.color, "value", 0):
                            embed_color = f"#{first_embed.color.value:06x}"
                        if first_embed.fields:
                            embed_fields = [
                                (f.name or "", f.value or "")
                                for f in first_embed.fields[:4]
                            ]

                    display_msg_text = msg_clean_content or ""
                    if not display_msg_text and not has_rich_embed:
                        display_msg_text = content_text or "(empty message)"

                    await render_desktop_discord_async(
                        author_name=author_name,
                        message_text=display_msg_text,
                        reaction_image_path=reaction_path,
                        output_path=out_png_path,
                        channel_name=channel_name,
                        timestamp=timestamp_str,
                        author_color=author_color,
                        avatar_path=avatar_path,
                        reply_author=reply_author,
                        reply_snippet=reply_snippet,
                        embed_author=embed_author,
                        embed_author_icon_path=embed_author_icon_path,
                        embed_color=embed_color,
                        embed_title=title or (first_embed.title if first_embed else None),
                        embed_description=description
                        or (first_embed.description if first_embed else None),
                        embed_fields=embed_fields,
                        embed_image_path=embed_image_path,
                    )

        with closing(discord.File(str(out_png_path), filename="forsen_reacts.png")) as result_file:
            await message.reply(file=result_file)

        chosen_meta = next(
            (r for r in reactions if r["id"] == reaction_path.stem), None
        )
        rarity_note = ""
        if chosen_meta is not None:
            chance_pct = int(round(float(chosen_meta.get("chance", 1.0)) * 100))
            rarity_note = f" ({chance_pct}% chance, rolled pool: {pool_size}/{len(reactions)})"

        ephemeral_lines = [
            "Forsen Reacts generated!",
            f"**Selected:** `{reaction_path.stem}`{rarity_note}",
            f"**Why:** {reason or 'No explanation provided.'}",
        ]
        await interaction.followup.send(
            "\n".join(ephemeral_lines),
            ephemeral=True,
        )

    except Exception as e:
        logger.exception(f"Error generating Forsen Reacts: {str(e)}")
        await interaction.followup.send(
            "An error occurred while generating Forsen Reacts. Please try again later.",
            ephemeral=True,
        )
    finally:
        for temp_file in temp_files:
            if temp_file and os.path.exists(temp_file):
                try:
                    logger.info(f"Cleaning up temporary file: {temp_file}")
                    await asyncio.to_thread(os.remove, temp_file)
                except Exception as e:
                    logger.error(f"Error cleaning up temporary file {temp_file}: {e}")


async def setup(bot):
    for name, data in AI_CONTEXT_MENUS.items():
        bot.tree.remove_command(name, type=data["type"])
        command = discord.app_commands.ContextMenu(
            name=name,
            callback=data["callback"],
            type=data["type"],
        )
        bot.tree.add_command(command)


async def teardown(bot):
    for name, data in AI_CONTEXT_MENUS.items():
        bot.tree.remove_command(name, type=data["type"])
