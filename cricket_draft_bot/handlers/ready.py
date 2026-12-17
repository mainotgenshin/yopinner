# handlers/ready.py
import asyncio
import html as _html
import logging
import time
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from telegram.error import BadRequest, RetryAfter
from telegram.helpers import escape_markdown
from game.state import load_match_state, save_match_state, evict_match_cache
from game.simulation import run_simulation
from utils.rate_limit import safe_answer_unauthorized, debouncer, _acquire_chat_slot, _CHAT_MSG_IS_PHOTO


def esc(t):
    return escape_markdown(str(t), version=1)


logger = logging.getLogger(__name__)

# Per-match lock prevents race condition when both players click READY concurrently
_READY_LOCKS: dict[str, asyncio.Lock] = {}


def _get_ready_lock(match_id: str) -> asyncio.Lock:
    if match_id not in _READY_LOCKS:
        if len(_READY_LOCKS) > 500:
            for mid in list(_READY_LOCKS.keys()):
                if not _READY_LOCKS[mid].locked():
                    _READY_LOCKS.pop(mid, None)
                    if len(_READY_LOCKS) <= 250:
                        break
        _READY_LOCKS[match_id] = asyncio.Lock()
    return _READY_LOCKS[match_id]


def build_ready_keyboard(bot_username: str | None, match) -> list[list[InlineKeyboardButton]]:
    """Build the inline keyboard for READY_CHECK (READY + Swap deep-link if swaps remain)."""
    keyboard = [[InlineKeyboardButton("🚀 READY", callback_data=f"ready_{match.match_id}")]]
    a_swaps = getattr(match.team_a, "swaps_used", 0)
    b_swaps = getattr(match.team_b, "swaps_used", 0)
    if (a_swaps < 1 or b_swaps < 1) and bot_username:
        swap_url = f"https://t.me/{bot_username}?start=swap_{match.match_id}"
        keyboard.append([InlineKeyboardButton("🔀 Swap Positions (1 Left)", url=swap_url)])
    return keyboard


def _build_ready_check_text(match) -> str:
    """Format the READY_CHECK draft board showing per-player readiness."""
    from handlers.draft import format_draft_board

    a_status = "✅" if match.team_a.is_ready else "⏳"
    b_status = "✅" if match.team_b.is_ready else "⏳"
    board = format_draft_board(match, include_turn=False)
    name_a_safe = _html.escape(match.team_a.owner_name or "Player 1")
    name_b_safe = _html.escape(match.team_b.owner_name or "Player 2")

    if not match.team_a.is_ready and not match.team_b.is_ready:
        status_line = "Waiting for both..."
    elif match.team_a.is_ready and match.team_b.is_ready:
        status_line = "All ready! Starting simulation..."
    else:
        status_line = "Waiting for ready..."

    return (
        f"{board}\n\n"
        f"✅ <b>Draft Complete!</b>\n\n"
        f"{name_a_safe}: {a_status}\n"
        f"{name_b_safe}: {b_status}\n\n"
        f"{status_line}"
    )


async def refresh_ready_check_board(bot, match, message=None) -> None:
    """Update the group draft board during READY_CHECK via the per-chat rate gate."""
    from utils.banners import get_banner_for_match

    msg_id = message.message_id if message else getattr(match, "draft_message_id", None)
    chat_id = message.chat_id if message else getattr(match, "chat_id", None)
    if not chat_id or not msg_id:
        return

    ready_text = _build_ready_check_text(match)
    keyboard = build_ready_keyboard(getattr(bot, "username", None), match)
    reply_markup = InlineKeyboardMarkup(keyboard)
    banner = await get_banner_for_match(match)
    media_is_url = bool(banner and str(banner).startswith("http"))
    href_text = f'<a href="{banner}">&#8205;</a>' + ready_text if media_is_url else ready_text

    debouncer.cancel_updates(chat_id, msg_id)
    await _acquire_chat_slot(chat_id)

    msg_key = (chat_id, msg_id)
    known_photo = _CHAT_MSG_IS_PHOTO.get(msg_key)
    if known_photo is None and message is not None:
        known_photo = bool(getattr(message, "photo", None))

    try:
        if known_photo is True:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=msg_id,
                caption=ready_text,
                reply_markup=reply_markup,
                parse_mode="HTML",
            )
            _CHAT_MSG_IS_PHOTO[msg_key] = True
        else:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=msg_id,
                    text=href_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                    disable_web_page_preview=(not media_is_url),
                )
                _CHAT_MSG_IS_PHOTO[msg_key] = False
            except BadRequest as e:
                err = str(e).lower()
                if "there is no text" in err or "only edit the caption" in err:
                    _CHAT_MSG_IS_PHOTO[msg_key] = True
                    await bot.edit_message_caption(
                        chat_id=chat_id,
                        message_id=msg_id,
                        caption=ready_text,
                        reply_markup=reply_markup,
                        parse_mode="HTML",
                    )
                elif "message is not modified" not in err:
                    raise
        debouncer.record_state(chat_id, msg_id, ready_text, reply_markup, banner)
    except BadRequest as e:
        if "message is not modified" in str(e).lower():
            debouncer.record_state(chat_id, msg_id, ready_text, reply_markup, banner)
        else:
            logger.warning(f"Ready board refresh skipped for {match.match_id}: {e}")
    except Exception as e:
        logger.warning(f"Ready board refresh failed for {match.match_id}: {e}")


async def _strip_board_buttons(bot, chat_id: int, message_id: int) -> None:
    """Best-effort removal of stale READY/Swap buttons when result had to be sent separately."""
    if not chat_id or not message_id:
        return
    try:
        await _acquire_chat_slot(chat_id)
        await bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=None,
        )
    except Exception:
        pass


async def _try_edit_result(bot, chat_id: int, msg_id: int, text: str, known_photo, parse_mode: str | None) -> bool:
    """Attempt to edit the existing draft board with the simulation result (caption or text)."""
    msg_key = (chat_id, msg_id)
    if known_photo is True:
        if len(text) > 1024:
            return False
        await bot.edit_message_caption(
            chat_id=chat_id,
            message_id=msg_id,
            caption=text,
            reply_markup=None,
            parse_mode=parse_mode,
        )
        _CHAT_MSG_IS_PHOTO[msg_key] = True
        return True

    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=msg_id,
            text=text,
            reply_markup=None,
            parse_mode=parse_mode,
        )
        _CHAT_MSG_IS_PHOTO[msg_key] = False
        return True
    except BadRequest as e:
        err = str(e).lower()
        if "there is no text" in err or "only edit the caption" in err:
            _CHAT_MSG_IS_PHOTO[msg_key] = True
            if len(text) > 1024:
                return False
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=msg_id,
                caption=text,
                reply_markup=None,
                parse_mode=parse_mode,
            )
            return True
        if "message is not modified" in err:
            return True
        raise


async def publish_simulation_result(bot, match, result_text: str, query=None, prefix: str = "") -> None:
    """
    Publish finished match result cleanly:
    - Cancels any pending debouncer edits on the draft board.
    - Edits the original draft board (clearing READY/Swap buttons).
    - If editing fails (rate limit, deleted message, caption > 1024), strips buttons from
      the old board and sends the result as a new message.
    """
    chat_id = match.chat_id
    msg_id = (
        query.message.message_id
        if query and getattr(query, "message", None)
        else getattr(match, "draft_message_id", None)
    )
    debouncer.cancel_updates(chat_id, getattr(match, "draft_message_id", None))
    if msg_id and msg_id != getattr(match, "draft_message_id", None):
        debouncer.cancel_updates(chat_id, msg_id)

    final_text = f"{prefix}{result_text}" if prefix else result_text
    edited = False

    if chat_id and msg_id:
        known_photo = _CHAT_MSG_IS_PHOTO.get((chat_id, msg_id))
        if known_photo is None and query and getattr(query, "message", None):
            known_photo = bool(getattr(query.message, "photo", None))

        for mode in ("Markdown", None):
            cur_photo = _CHAT_MSG_IS_PHOTO.get((chat_id, msg_id), known_photo)
            if cur_photo is True and len(final_text) > 1024:
                break
            try:
                await _acquire_chat_slot(chat_id)
                edited = await _try_edit_result(bot, chat_id, msg_id, final_text, cur_photo, mode)
                if edited:
                    break
            except Exception as edit_err:
                if mode == "Markdown":
                    logger.warning(f"Failed to edit simulation result with Markdown for {match.match_id}: {edit_err}")
                else:
                    logger.error(f"Failed plain-text edit of simulation result for {match.match_id}: {edit_err}")

    if not edited:
        await _strip_board_buttons(bot, chat_id, msg_id)
        try:
            await bot.send_message(chat_id=chat_id, text=final_text, parse_mode="Markdown")
        except RetryAfter as retry_err:
            wait = retry_err.retry_after + 1
            logger.warning(f"Flood control on result send, retrying in {wait}s")
            await asyncio.sleep(wait)
            try:
                await bot.send_message(chat_id=chat_id, text=final_text, parse_mode="Markdown")
            except Exception:
                try:
                    await bot.send_message(chat_id=chat_id, text=final_text, parse_mode=None)
                except Exception as final_e:
                    logger.error(f"Final retry also failed sending result: {final_e}")
        except Exception as send_e:
            logger.warning(f"Markdown send failed: {send_e}. Retrying as plain text...")
            try:
                await bot.send_message(chat_id=chat_id, text=final_text, parse_mode=None)
            except Exception as fallback_e:
                logger.error(f"Fallback send_message also failed: {fallback_e}")


async def auto_simulate_match(bot, match_id: str, delay: float = 0.0) -> None:
    """
    Shared 5-min auto-ready / startup-recovery simulation runner.
    Replaces duplicate logic in handlers/draft.py and main.py and ensures the
    stale READY board is updated or stripped of buttons.
    """
    if delay > 0:
        await asyncio.sleep(delay)

    lock = _get_ready_lock(match_id)
    async with lock:
        try:
            match = await load_match_state(match_id)
            if not match or match.state != "READY_CHECK":
                return  # Already simulated, cancelled, or no longer in READY_CHECK

            match.state = "SIMULATING"
            match.team_a.is_ready = True
            match.team_b.is_ready = True
            await save_match_state(match)

            try:
                result_text = await run_simulation(match, bot=bot)
            except Exception as sim_e:
                logger.error(f"Auto-simulation failed for {match_id}: {sim_e}", exc_info=True)
                match.state = "READY_CHECK"
                match.team_a.is_ready = False
                match.team_b.is_ready = False
                await save_match_state(match)
                return

            match.state = "FINISHED"
            match.finished_at = time.time()
            await save_match_state(match)
            evict_match_cache(match_id)

            await publish_simulation_result(
                bot,
                match,
                result_text,
                prefix="⏰ *Auto-Ready triggered (5min timeout)*\n\n",
            )

            pinned_id = getattr(match, "pinned_message_id", None)
            if pinned_id:
                from handlers.draft import queue_unpin
                queue_unpin(match.chat_id, pinned_id)
        except Exception as e:
            logger.error(f"Auto-simulate failed for {match_id}: {e}")
        finally:
            _READY_LOCKS.pop(match_id, None)


async def handle_ready(update: Update, context: ContextTypes.DEFAULT_TYPE, match_id_override=None):
    query = update.callback_query

    if match_id_override:
        match_id = match_id_override
    else:
        data = query.data
        match_id = "_".join(data.split("_")[1:])

    async def safe_answer(text, alert=True):
        if query:
            try:
                await query.answer(text, show_alert=alert)
            except Exception:
                pass

    lock = _get_ready_lock(match_id)
    async with lock:
        match = await load_match_state(match_id)
        if not match:
            await safe_answer("Match expired.", alert=True)
            _READY_LOCKS.pop(match_id, None)
            return

        user_id = query.from_user.id if query else None

        # Check concurrency state — includes FINISHED
        if match.state in ["SIMULATING", "COMPLETED", "FINISHED"]:
            await safe_answer("Simulation is already running or complete!", alert=True)
            if match.state in ("COMPLETED", "FINISHED"):
                _READY_LOCKS.pop(match_id, None)
            return

        # Mark user as ready (skip redundant DB write / edit on repeat tap)
        if user_id:
            p_a = int(getattr(match.team_a, "owner_id", 0) or 0) if getattr(match, "team_a", None) else 0
            p_b = int(getattr(match.team_b, "owner_id", 0) or 0) if getattr(match, "team_b", None) else 0
            if user_id not in (p_a, p_b):
                await safe_answer_unauthorized(query, "⛔ You are not part of this match.")
                return
            if user_id == p_a:
                if match.team_a.is_ready and not match.team_b.is_ready:
                    await safe_answer("You are already ready! Waiting for opponent.", alert=False)
                    return
                match.team_a.is_ready = True
                await safe_answer("You are ready!", alert=False)
            elif user_id == p_b:
                if match.team_b.is_ready and not match.team_a.is_ready:
                    await safe_answer("You are already ready! Waiting for opponent.", alert=False)
                    return
                match.team_b.is_ready = True
                await safe_answer("You are ready!", alert=False)

        await save_match_state(match)

        # Check if both ready
        if match.team_a.is_ready and match.team_b.is_ready:
            # Prevent double-entry and stop pending debouncer updates
            match.state = "SIMULATING"
            await save_match_state(match)
            debouncer.cancel_updates(match.chat_id, getattr(match, "draft_message_id", None))

            # Run Simulation with complete exception safety
            try:
                result_text = await run_simulation(match, bot=context.bot)
            except Exception as sim_err:
                logger.error(f"Simulation failed for match {match_id}: {sim_err}", exc_info=True)
                match.state = "READY_CHECK"
                match.team_a.is_ready = False
                match.team_b.is_ready = False
                await save_match_state(match)
                try:
                    await context.bot.send_message(
                        chat_id=match.chat_id,
                        text="⚠️ *An error occurred while simulating the match.* Both players please click 🚀 READY again.",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
                return

            match.state = "FINISHED"
            match.finished_at = time.time()
            await save_match_state(match)
            evict_match_cache(match_id)

            # Clean up lock for finished match
            _READY_LOCKS.pop(match_id, None)

            await publish_simulation_result(context.bot, match, result_text, query=query)

            # Auto-unpin the draft board immediately after result (non-blocking)
            pinned_id = getattr(match, "pinned_message_id", None)
            if pinned_id:
                async def _bg_unpin(bot, chat_id, msg_id):
                    try:
                        await bot.unpin_chat_message(chat_id=chat_id, message_id=msg_id)
                    except Exception:
                        pass
                asyncio.create_task(_bg_unpin(context.bot, match.chat_id, pinned_id))
        else:
            # Update message to show who is ready, keeping the full board visible
            await refresh_ready_check_board(
                context.bot,
                match,
                message=query.message if query else None,
            )
