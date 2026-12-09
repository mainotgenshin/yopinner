# handlers/draft.py
import dataclasses
import time
import asyncio
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.ext import ContextTypes
import logging
from game.state import load_match_state, save_match_state, draw_player_for_turn, switch_turn, evict_match_cache
from game.models import Match, Player
from database import get_player
from utils.validators import validate_draft_action
from config import (
    MAX_REDRAWS, POSITIONS_T20, POSITIONS_TEST, POSITIONS_FIFA, POSITIONS_WWE, POSITIONS_PKL,
    DRAFT_BANNER_URL, DRAFT_BANNER_ODI, DRAFT_BANNER_INTL, DRAFT_BANNER_IPL,
    DRAFT_BANNER_TEST, DRAFT_BANNER_FIFA, DRAFT_BANNER_WWE, DRAFT_BANNER_PKL
)
from utils.banners import get_banner_for_match, get_banner_for_mode
from utils.rate_limit import safe_answer_unauthorized
from telegram.helpers import escape_markdown

def esc(t):
    return escape_markdown(str(t), version=1)


logger = logging.getLogger(__name__)

# Cache for Banner File ID to prevent re-uploads
CACHED_BANNERS = {}

# Concurrency Control
PROCESSING_LOCKS = set()
_TERMINATE_LOCKS: dict = {}

def _get_terminate_lock(match_id: str) -> asyncio.Lock:
    if match_id not in _TERMINATE_LOCKS:
        _TERMINATE_LOCKS[match_id] = asyncio.Lock()
    return _TERMINATE_LOCKS[match_id]

# Per-user click cooldown — prevents button spam on draft actions.
# If the same user clicks again within _CLICK_COOLDOWN seconds, they get
# an instant toast and the action is discarded (zero DB/API cost).
_USER_CLICK_TIMES: dict = {}  # user_id -> float (asyncio event loop time)
_CLICK_COOLDOWN = 1.0         # seconds minimum between draft button clicks (stops rapid double-taps without blocking responsive players)
_TERMINATE_COOLDOWN = 2.0     # seconds minimum between terminate button clicks

def _record_user_click(user_id: int, now: float) -> None:
    _USER_CLICK_TIMES[user_id] = now
    if len(_USER_CLICK_TIMES) > 500:
        cutoff = now - 60
        for uid in list(_USER_CLICK_TIMES.keys()):
            if _USER_CLICK_TIMES[uid] < cutoff:
                _USER_CLICK_TIMES.pop(uid, None)

# ── Background Unpin Queue (Option 3 Peak Optimization) ───────────────────
# Finished matches queue their draft boards here instead of calling unpin_chat_message
# immediately. The background maintenance loop unpins them during idle intervals,
# preventing unpin requests from stealing rate-limit quota from active matches.
PENDING_UNPINS: set = set()  # set of (chat_id, message_id) tuples

def queue_unpin(chat_id: int, message_id: int) -> None:
    """Queue a message to be unpinned silently in the background during idle moments."""
    if chat_id and message_id:
        PENDING_UNPINS.add((int(chat_id), int(message_id)))



# ── AFK Forfeit System ──────────────────────────────────────────────────
AFK_TASKS: dict = {}  # match_id -> asyncio.Task
AFK_TIMEOUT = 300    # 5 minutes

async def _afk_forfeit(match_id: str, expected_turn: int, bot, chat_id: int):
    """Fires after AFK_TIMEOUT seconds if the same player still hasn't moved."""
    await asyncio.sleep(AFK_TIMEOUT)
    try:
        match = await load_match_state(match_id)
        if not match or match.state != "DRAFTING":
            return
        if int(match.current_turn) != int(expected_turn):
            return  # Player moved before timeout

        afk_team = match.team_a if int(match.team_a.owner_id) == int(expected_turn) else match.team_b
        opp_team  = match.team_b if afk_team is match.team_a else match.team_a

        # Record loss for AFK player only; opponent gets no win/loss
        from database import update_user_stats, get_db
        try:
            await update_user_stats(afk_team.owner_id, afk_team.owner_name, "L", mode=match.mode)
        except Exception as e:
            logger.error(f"AFK forfeit stats update failed: {e}")

        match.state = "FINISHED"
        import time as _t
        match.finished_at = _t.time()
        await save_match_state(match)
        evict_match_cache(match_id)
        from utils.rate_limit import debouncer
        debouncer.cancel_updates(chat_id, match.draft_message_id)

        # Deduct 20 card coins and 10 RP from forfeiting user (NO winner/RP awarded to opponent)
        try:
            from database import deduct_card_coins, update_ranked_and_exp
            await deduct_card_coins(afk_team.owner_id, 20)
            await update_ranked_and_exp(afk_team.owner_id, afk_team.owner_name, -10, 0)
            coin_note = " \n💸 *-20 card coins & -10 RP deducted.*"
        except Exception as e:
            logger.error(f"AFK forfeit deduction failed: {e}")
            coin_note = ""
        msg = f"💤 *{esc(afk_team.owner_name)} forfeited due to being AFK for 5 mins.*{coin_note}"
        try:
            if match.draft_message_id:
                try:
                    await bot.edit_message_caption(
                        chat_id=chat_id,
                        message_id=match.draft_message_id,
                        caption=msg,
                        reply_markup=None,
                        parse_mode="Markdown"
                    )
                except Exception:
                    try:
                        await bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=match.draft_message_id,
                            text=msg,
                            reply_markup=None,
                            parse_mode="Markdown"
                        )
                    except Exception:
                        await bot.send_message(chat_id=chat_id, text=msg, parse_mode="Markdown")
            else:
                await bot.send_message(chat_id=chat_id, text=msg, parse_mode="Markdown")
        except Exception:
            pass
        # Queue pinned board for background unpin (zero quota collision)
        if getattr(match, 'pinned_message_id', None):
            queue_unpin(chat_id, match.pinned_message_id)
        try:
            db = get_db()
            await db.matches.delete_one({"match_id": match_id})
        except Exception:
            pass

    except Exception as e:
        logger.error(f"_afk_forfeit error for {match_id}: {e}")
    finally:
        AFK_TASKS.pop(match_id, None)
        _TERMINATE_LOCKS.pop(match_id, None)

def cancel_afk_timer(match_id: str):
    """Explicitly cancels and pops any active AFK timer task for this match."""
    task = AFK_TASKS.pop(match_id, None)
    if task and not task.done():
        task.cancel()

def _reset_afk_timer(match: Match, bot, chat_id: int):
    """Cancel any existing AFK task and start a fresh 10-min timer for current turn."""
    cancel_afk_timer(match.match_id)
    match.turn_deadline = time.time() + AFK_TIMEOUT
    asyncio.create_task(save_match_state(match))
    task = asyncio.create_task(
        _afk_forfeit(match.match_id, int(match.current_turn), bot, chat_id)
    )
    AFK_TASKS[match.match_id] = task

def start_forfeit_timer_on_startup(match: Match, bot):
    """Reschedule the AFK forfeit timer on bot startup based on remaining turn_deadline."""
    if match.state != "DRAFTING":
        return
    now = time.time()
    if match.turn_deadline > 0:
        remaining = match.turn_deadline - now
        if remaining <= 0:
            # Already expired, trigger forfeit immediately
            asyncio.create_task(_afk_forfeit(match.match_id, int(match.current_turn), bot, match.chat_id))
            return
    else:
        remaining = AFK_TIMEOUT
        match.turn_deadline = now + AFK_TIMEOUT
        asyncio.create_task(save_match_state(match))

    old = AFK_TASKS.pop(match.match_id, None)
    if old and not old.done():
        old.cancel()

    async def _afk_forfeit_startup():
        await asyncio.sleep(remaining)
        try:
            m = await load_match_state(match.match_id)
            if m and m.state == "DRAFTING" and int(m.current_turn) == int(match.current_turn):
                await _afk_forfeit(match.match_id, int(match.current_turn), bot, match.chat_id)
        except Exception:
            pass
    AFK_TASKS[match.match_id] = asyncio.create_task(_afk_forfeit_startup())


async def handle_draft_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data

    # ── Per-user click cooldown ───────────────────────────────────────────────
    # Cheapest possible guard: one dict lookup, zero DB/API cost.
    # Prevents the same user spamming buttons and wasting rate-limit quota.
    # Cancel and replace_start are exempt — they must always respond immediately.
    _user_id = query.from_user.id
    _now = asyncio.get_event_loop().time()
    _is_exempt = (data.startswith("replace_cancel_") or data.startswith("replace_start_"))
    if not _is_exempt and _now - _USER_CLICK_TIMES.get(_user_id, 0) < _CLICK_COOLDOWN:
        try:
            await query.answer("⏳ Please wait before clicking again.", show_alert=False)
        except Exception:
            pass
        return
    _record_user_click(_user_id, _now)
    # ─────────────────────────────────────────────────────────────────────────


    parts = data.split('_')
    action = parts[0]

    # Parsing ID logic — use | as separator between match_id and slot
    # to safely handle slot names with spaces (e.g. "All Rounder", "High Flyer")
    # Backward-compat: old matches before the | fix still send _ separator
    if action == "assign":
        # format: assign_{match_id}|{slot}  (new)
        # format: assign_{match_id}_{slot}  (old, slot has no spaces in this path)
        if '|' in data:
            pipe_idx = data.index('|')
            slot = data[pipe_idx + 1:]
            match_id = data[len('assign_'):pipe_idx]
        else:
            # Old format fallback: last underscore-separated token is the slot
            # match_id = ownerid_timestamp (2 parts), slot is the rest
            match_id = f"{parts[1]}_{parts[2]}"
            slot = "_".join(parts[3:])
    elif action == "replace":
        sub = parts[1]
        if sub == "exec":
            # format: replace_exec_{match_id}|{slot}  (new)
            # format: replace_exec_{match_id}_{slot}  (old)
            if '|' in data:
                pipe_idx = data.index('|')
                slot = data[pipe_idx + 1:]
                match_id = data[len('replace_exec_'):pipe_idx]
            else:
                match_id = f"{parts[2]}_{parts[3]}"
                slot = "_".join(parts[4:])
        else:
            match_id = "_".join(parts[2:])
    else:
        # draw / redraw
        match_id = "_".join(parts[1:])

    # Locking — cancel must ALWAYS bypass the lock so it responds instantly
    _is_cancel = data.startswith("replace_cancel_")
    if not _is_cancel and match_id in PROCESSING_LOCKS:
        logger.info(f"Locked request ignored for {match_id}")
        try:
            await query.answer("⏳ Processing previous action...", show_alert=False)
        except Exception:
            pass
        return

    if not _is_cancel:
        PROCESSING_LOCKS.add(match_id)



    async def safe_answer(text, alert=True):
        try:
            await query.answer(text, show_alert=alert)
        except Exception:
            pass # Ignore expiry
    
    try:
        match = await load_match_state(match_id)
        if not match:
            logger.error(f"Match not found: {match_id}")
            await safe_answer("⚠️ Match ended or expired (Admin reset or maintenance).", alert=True)
            return

        if getattr(match, "state", "DRAFTING") != "DRAFTING":
            if match.state == "FINISHED":
                await safe_answer("⚠️ This match has already finished.", alert=True)
            else:
                await safe_answer("⏳ Drafting is complete! Use 🚀 READY on the latest board.", alert=True)
            return
            
        # Check turn — cast both to int to guard against str/int type mismatch from MongoDB
        user_id = int(query.from_user.id) if query and getattr(query, 'from_user', None) else 0
        if not user_id:
            return
        p_a = int(getattr(match.team_a, 'owner_id', 0) or 0) if getattr(match, 'team_a', None) else 0
        p_b = int(getattr(match.team_b, 'owner_id', 0) or 0) if getattr(match, 'team_b', None) else 0

        # 1. Random spectator check: silently drop repeat taps from non-participants (0 API calls, 0 DB queries)
        if user_id not in (p_a, p_b):
            await safe_answer_unauthorized(query, "⛔ You are not a player in this match!")
            return

        # 2. Opponent check: waiting for opponent's turn
        if user_id != int(match.current_turn):
            await safe_answer_unauthorized(query, "⏳ Opponent's turn! Please wait for their pick.", cooldown=2.5)
            return


        # Turn is correct — answer immediately to stop spinner (cancel answers with its own toast)
        if not _is_cancel:
            try:
                await query.answer()
            except Exception:
                pass

        # Reset terminate votes on any active draft move (#1: Reset on Move)
        if action in ("draw", "assign", "redraw", "replace"):
            if getattr(match, 'terminate_votes', None):
                match.terminate_votes = []
                match.terminate_requested_at = 0.0

        if action == "draw":
            await handle_draw(update, context, match)
        
        elif action == "assign":
            if not match.pending_player_id:
                # Double-check state in case of race?
                await safe_answer("Player already assigned! Please wait...", alert=True)
                return
            await handle_assign(update, context, match, match.pending_player_id, slot)
            
        elif action == "redraw":
            await handle_redraw(update, context, match)
            
        elif action == "replace":
            sub = parts[1]
            if sub == "start":
                await handle_replace_start(update, context, match)
            elif sub == "exec":
                await handle_replace_exec(update, context, match, slot)
            elif sub == "cancel":
                await handle_replace_cancel(update, context, match)
            
    except Exception as e:
        logger.error(f"Error in draft handler: {e}")
        import traceback
        traceback.print_exc()
    finally:
        if match_id in PROCESSING_LOCKS:
            PROCESSING_LOCKS.remove(match_id)


def format_draft_board(match: Match, include_turn: bool = True) -> str:
    """Creates the text for the draft board (Static UI Rule 1)."""
    import html as _html
    def format_team(team):
        name_clean = _html.escape(team.owner_name or "Player")
        lines = [f"🔵 <b>{name_clean}</b>" if team == match.team_a else f"🔴 <b>{name_clean}</b>"]
        display_slots = getattr(team, 'drafted_slots', None) or team.slots
        for slot, player in display_slots.items():
            val = _html.escape(player.name) if player else ". . ."
            lines.append(f"• {slot}: {val}")
        return "\n".join(lines)

    board = f"🏁 <b>Drafting Phase</b>\n\n"
    board += format_team(match.team_a) + "\n\n"
    board += format_team(match.team_b)

    if include_turn:
        current_name = match.team_a.owner_name if match.current_turn == match.team_a.owner_id else match.team_b.owner_name
        board += f"\n\n🎯 <b>Turn:</b> {_html.escape(current_name or 'Player')}"

    return board


import asyncio
from utils.rate_limit import debouncer

def _get_active_terminate_votes(match: Match) -> list:
    """Return active terminate votes, auto-expiring after 60 seconds TTL (#3)."""
    term_votes = getattr(match, 'terminate_votes', None) or []
    if term_votes:
        req_at = getattr(match, 'terminate_requested_at', 0.0) or 0.0
        if time.time() - req_at > 60:
            match.terminate_votes = []
            match.terminate_requested_at = 0.0
            return []
    return term_votes

def _make_draw_keyboard(match: Match) -> list:
    """Build the standard draft board keyboard with Draw and Terminate buttons."""
    term_votes = _get_active_terminate_votes(match)
    return [
        [InlineKeyboardButton("🎲 Draw Player", callback_data=f"draw_{match.match_id}")],
        [InlineKeyboardButton(f"🏳️ Terminate {len(term_votes)}/2", callback_data=f"terminate|{match.match_id}")]
    ]

async def update_draft_message(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match, caption: str, keyboard: list, media=None, synchronous: bool = False):
    """
    Unified handler to update the draft message using the Rate Limiter (Debouncer).
    Logic:
    - If no message exists, send a new one synchronously.
    - If message exists and synchronous=True, edit it immediately to prevent race conditions.
    - If message exists and synchronous=False, push the update to the Debouncer queue to prevent Error 429.
    """
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    # 1. Initial Creation (Synchronous)
    if not match.draft_message_id:
        media_is_url = bool(media and str(media).startswith("http"))
        if media_is_url:
            href_text = f'<a href="{media}">&#8205;</a>' + caption
            msg = await context.bot.send_message(
                chat_id=match.chat_id, text=href_text,
                reply_markup=reply_markup, parse_mode="HTML",
                disable_web_page_preview=False
            )
        elif media:
            msg = await context.bot.send_photo(
                chat_id=match.chat_id, photo=media, caption=caption,
                reply_markup=reply_markup, parse_mode="HTML"
            )
        else:
            msg = await context.bot.send_message(
                chat_id=match.chat_id, text=caption,
                reply_markup=reply_markup, parse_mode="HTML"
            )
        
        match.draft_message_id = msg.message_id
        # Auto-pin the draft board in background
        async def _bg_pin():
            try:
                await context.bot.pin_chat_message(
                    chat_id=match.chat_id,
                    message_id=msg.message_id,
                    disable_notification=True
                )
                from game.state import load_match_state as _bg_load, save_match_state as _bg_save
                m = await _bg_load(match.match_id)
                if m:
                    m.pinned_message_id = msg.message_id
                    await _bg_save(m)
            except Exception:
                pass
        asyncio.create_task(_bg_pin())

        await save_match_state(match)
        return

    # 2. Synchronous Edit
    if synchronous:
        media_is_url = bool(media and str(media).startswith("http"))
        from utils.rate_limit import _CHAT_MSG_IS_PHOTO
        msg_key = (match.chat_id, match.draft_message_id)
        known_photo = _CHAT_MSG_IS_PHOTO.get(msg_key)
        try:
            if known_photo is True:
                await context.bot.edit_message_caption(
                    chat_id=match.chat_id,
                    message_id=match.draft_message_id,
                    caption=caption,
                    reply_markup=reply_markup,
                    parse_mode="HTML"
                )
            elif media_is_url:
                href_text = f'<a href="{media}">&#8205;</a>' + caption
                try:
                    await context.bot.edit_message_text(
                        chat_id=match.chat_id,
                        message_id=match.draft_message_id,
                        text=href_text,
                        reply_markup=reply_markup,
                        parse_mode="HTML",
                        disable_web_page_preview=False
                    )
                    _CHAT_MSG_IS_PHOTO[msg_key] = False
                except Exception as e:
                    err = str(e).lower()
                    if "there is no text" in err or "only edit the caption" in err:
                        _CHAT_MSG_IS_PHOTO[msg_key] = True
                        # It's a photo message — fall back to edit_message_caption
                        await context.bot.edit_message_caption(
                            chat_id=match.chat_id,
                            message_id=match.draft_message_id,
                            caption=caption,
                            reply_markup=reply_markup,
                            parse_mode="HTML"
                        )
                    else:
                        raise
            elif media:
                try:
                    await context.bot.edit_message_media(
                        chat_id=match.chat_id,
                        message_id=match.draft_message_id,
                        media=InputMediaPhoto(media=media, caption=caption, parse_mode="HTML"),
                        reply_markup=reply_markup
                    )
                except Exception as e:
                    err = str(e).lower()
                    if "there is no caption" in err or "not a media message" in err:
                        # It's a text message — edit as text
                        await context.bot.edit_message_text(
                            chat_id=match.chat_id,
                            message_id=match.draft_message_id,
                            text=caption,
                            reply_markup=reply_markup,
                            parse_mode="HTML"
                        )
                    else:
                        raise
            else:
                await context.bot.edit_message_text(
                    chat_id=match.chat_id,
                    message_id=match.draft_message_id,
                    text=caption,
                    reply_markup=reply_markup,
                    parse_mode="HTML"
                )
        except Exception as e:
            if "message is not modified" in str(e).lower():
                debouncer.record_state(match.chat_id, match.draft_message_id, caption, reply_markup, media)
                return
            logger.warning(f"Synchronous draft board edit failed: {e}. Falling back to recreation...")
            await debouncer._recreate_message(match, context.bot, caption, reply_markup, media, "HTML")
        debouncer.record_state(match.chat_id, match.draft_message_id, caption, reply_markup, media)
        return



    # 3. Batched Editing (Asynchronous)
    await debouncer.schedule_update(match, context.bot, caption, reply_markup, media=media, parse_mode="HTML")


async def _refresh_draft_ui_for_terminate(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match):
    """Rebuild and push the current draft board via the debouncer after a terminate vote/retract."""
    if match.pending_player_id:
        player = await get_player(match.pending_player_id)
        if player:
            current_team = match.team_a if match.team_a.owner_id == match.current_turn else match.team_b
            import html as _html
            owner_safe = _html.escape(current_team.owner_name or "Player")
            p_name_safe = _html.escape(player.get('name', 'Player'))
            card_caption = f"✨ ⚔️ <b>{owner_safe}'s turn</b>\nPulled: <b>{p_name_safe}</b>\nAssign a position:"

            if match.mode == "FIFA":
                active_positions = POSITIONS_FIFA
            elif "WWE" in match.mode:
                active_positions = POSITIONS_WWE
            elif "Test" in match.mode:
                active_positions = POSITIONS_TEST
            elif match.mode in ("PKL", "Kabaddi"):
                active_positions = POSITIONS_PKL
            else:
                active_positions = POSITIONS_T20

            keyboard = []
            row = []
            for pos in active_positions:
                if not current_team.slots.get(pos):
                    row.append(InlineKeyboardButton(f"🟢 {pos}", callback_data=f"assign_{match.match_id}|{pos}"))
                if len(row) == 2:
                    keyboard.append(row)
                    row = []
            if row:
                keyboard.append(row)

            footer_row = []
            if current_team.redraws_remaining > 0:
                footer_row.append(InlineKeyboardButton(f"🗑 Skip ({current_team.redraws_remaining})", callback_data=f"redraw_{match.match_id}"))
            if current_team.replacements_remaining > 0 and any(current_team.slots.values()):
                footer_row.append(InlineKeyboardButton(f"♻️ Replace ({current_team.replacements_remaining})", callback_data=f"replace_start_{match.match_id}"))
            if footer_row:
                keyboard.append(footer_row)

            term_votes = _get_active_terminate_votes(match)
            keyboard.append([InlineKeyboardButton(f"🏳️ Terminate {len(term_votes)}/2", callback_data=f"terminate|{match.match_id}")])

            p_data = player
            if match.mode == "FIFA":
                custom_url = p_data.get("fifa_image_url") or p_data.get("image_url")
                if custom_url and str(custom_url).startswith("http") and "ratings-images-prod.pulse.ea.com" not in str(custom_url):
                    media = custom_url
                else:
                    media = (p_data.get("image_file_id") or p_data.get("fifa_image_url") or
                             p_data.get("image_url") or DRAFT_BANNER_FIFA)
            elif "WWE" in match.mode:
                media = (p_data.get("wwe_image_url") or p_data.get("image_url") or
                         p_data.get("image_file_id") or DRAFT_BANNER_WWE)
            elif match.mode == "Test":
                media = (p_data.get("test_image_url") or p_data.get("image_url") or
                         p_data.get("image_file_id") or DRAFT_BANNER_TEST)
            elif "IPL" in match.mode:
                media = (p_data.get("ipl_image_url") or p_data.get("image_url") or
                         p_data.get("ipl_image_file_id") or p_data.get("image_file_id") or DRAFT_BANNER_IPL)
            elif match.mode in ("PKL", "Kabaddi"):
                media = (p_data.get("cards", {}).get("pkl", {}).get("image") or
                         p_data.get("pkl_image_url") or p_data.get("image_url") or
                         p_data.get("image_file_id") or DRAFT_BANNER_PKL)
            else:
                media = (p_data.get("odi_image_url") or p_data.get("image_url") or
                         p_data.get("odi_image_file_id") or p_data.get("image_file_id") or DRAFT_BANNER_ODI)

            await update_draft_message(update, context, match, card_caption, keyboard, media=media, synchronous=False)
            return

    board_text = format_draft_board(match)
    keyboard = _make_draw_keyboard(match)
    banner = await get_banner_for_match(match)
    await update_draft_message(update, context, match, board_text, keyboard, media=banner, synchronous=False)


async def handle_draw(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match, synchronous: bool = False):
    # Prevent double-draw if already pending
    player = None
    if match.pending_player_id:
        p_data = await get_player(match.pending_player_id)
        if p_data:
            player = p_data


    if not player:
        player = await draw_player_for_turn(match)
        
    if not player:
        try:
            await update.callback_query.answer("No eligible players left!", show_alert=True)
        except: pass
        return
        
    match.pending_player_id = player['player_id']
    # Background the DB save — user doesn't need to wait for it.
    asyncio.create_task(save_match_state(match))

    # NOTE: AFK timer is reset AFTER update_draft_message below,
    # ensuring the player sees the assign buttons before the 10-min clock starts.
    
    current_team = match.team_a if match.team_a.owner_id == match.current_turn else match.team_b
    
    import html as _html
    owner_safe = _html.escape(current_team.owner_name or "Player")
    p_name_safe = _html.escape(player.get('name', 'Player'))
    card_caption = f"✨ ⚔️ <b>{owner_safe}'s turn</b>\nPulled: <b>{p_name_safe}</b>\nAssign a position:"

    
    # Buttons for Card
    keyboard = []
    
    if match.mode == "FIFA":
        active_positions = POSITIONS_FIFA
    elif "WWE" in match.mode:
        active_positions = POSITIONS_WWE
    elif "Test" in match.mode:
        active_positions = POSITIONS_TEST
    elif match.mode in ("PKL", "Kabaddi"):
        active_positions = POSITIONS_PKL
    else:
        active_positions = POSITIONS_T20
        
    row = []
    for pos in active_positions:
        if not current_team.slots.get(pos):
            # Unfilled -> Enabled
            row.append(InlineKeyboardButton(f"🟢 {pos}", callback_data=f"assign_{match.match_id}|{pos}"))
        # else: Do not append (Hidden)
             
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row: keyboard.append(row)
    
    # Footer Actions (Skip & Replace)
    footer_row = []
    if current_team.redraws_remaining > 0:
        footer_row.append(InlineKeyboardButton(f"🗑 Skip ({current_team.redraws_remaining})", callback_data=f"redraw_{match.match_id}"))
    
    if current_team.replacements_remaining > 0 and any(current_team.slots.values()):
        footer_row.append(InlineKeyboardButton(f"♻️ Replace ({current_team.replacements_remaining})", callback_data=f"replace_start_{match.match_id}"))
        
    if footer_row:
        keyboard.append(footer_row)
    
    # Terminate button (Feature #8: mutual match termination)
    term_votes = _get_active_terminate_votes(match)
    keyboard.append([InlineKeyboardButton(f"🏳️ Terminate {len(term_votes)}/2", callback_data=f"terminate|{match.match_id}")])
    
    # Get Player Image — use web URL first (for href), fall back to file_id
    p_data = player

    if match.mode == "FIFA":
        custom_url = p_data.get("fifa_image_url") or p_data.get("image_url")
        if custom_url and str(custom_url).startswith("http") and "ratings-images-prod.pulse.ea.com" not in str(custom_url):
            media = custom_url
        else:
            media = (p_data.get("image_file_id") or p_data.get("fifa_image_url") or
                     p_data.get("image_url") or DRAFT_BANNER_FIFA)
        default_banner = DRAFT_BANNER_FIFA

    elif "WWE" in match.mode:
        media = (p_data.get("wwe_image_url") or p_data.get("image_url") or
                 p_data.get("image_file_id") or DRAFT_BANNER_WWE)
        default_banner = DRAFT_BANNER_WWE
    elif match.mode == "Test":
        media = (p_data.get("test_image_url") or p_data.get("image_url") or
                 p_data.get("image_file_id") or DRAFT_BANNER_TEST)
        default_banner = DRAFT_BANNER_TEST
    elif "IPL" in match.mode:
        media = (p_data.get("ipl_image_url") or p_data.get("image_url") or
                 p_data.get("ipl_image_file_id") or p_data.get("image_file_id") or DRAFT_BANNER_IPL)
        default_banner = DRAFT_BANNER_IPL
    elif match.mode in ("PKL", "Kabaddi"):
        media = (p_data.get("cards", {}).get("pkl", {}).get("image") or
                 p_data.get("pkl_image_url") or p_data.get("image_url") or
                 p_data.get("image_file_id") or DRAFT_BANNER_PKL)
        default_banner = DRAFT_BANNER_PKL
    else:  # ODI / International
        media = (p_data.get("odi_image_url") or p_data.get("image_url") or
                 p_data.get("odi_image_file_id") or p_data.get("image_file_id") or DRAFT_BANNER_ODI)
        default_banner = DRAFT_BANNER_ODI

    # Update the single message to show the card
    await update_draft_message(update, context, match, card_caption, keyboard, media=media, synchronous=synchronous)



    # Reset AFK timer AFTER UI is queued — player has 5 min to assign
    _reset_afk_timer(match, context.bot, match.chat_id)



async def handle_assign(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match, player_id: str, slot: str):
    
    p_data = await get_player(player_id)
    if not p_data:
        # Rare edge case: player deleted from DB while match was in progress.
        # Return without changing match state so the player can retry by clicking again.
        logger.error(f"handle_assign: player {player_id} not found in DB — match {match.match_id}")
        try:
            await update.callback_query.answer(
                "⚠️ Error loading player data. Please click the position again to retry.",
                show_alert=True
            )
        except Exception:
            pass
        return
    current_team = match.team_a if match.team_a.owner_id == match.current_turn else match.team_b

    # Filter p_data to only known fields
    known_fields = {f.name for f in dataclasses.fields(Player)}
    filtered_data = {k: v for k, v in p_data.items() if k in known_fields}
    
    # Assign
    current_team.slots[slot] = Player(**filtered_data)

    # REMOVE FROM POOL
    if player_id in match.draft_pool:
        match.draft_pool.remove(player_id)
        match.draft_pool_removed.append(player_id)  # Delta tracking
    else:
        logger.warning(f"DEBUG: {player_id} was assigned but not found in pool!")

    match.pending_player_id = None
    
    # Check Complete
    if match.team_a.is_complete() and match.team_b.is_complete():
        import time
        match.state = "READY_CHECK"
        match.draft_completed_at = time.time()  # Timestamp for 5-min auto-ready
        # Snapshot drafted positions for pure stealth blind swapping
        match.team_a.drafted_slots = dict(match.team_a.slots)
        match.team_b.drafted_slots = dict(match.team_b.slots)
        await save_match_state(match)

        # Start 5-min auto-simulate timer (live — not just on startup recovery)
        async def _auto_ready_live(bot, match_id, chat_id):
            await asyncio.sleep(300)  # 5 minutes
            from handlers.ready import _get_ready_lock
            lock = _get_ready_lock(match_id)
            async with lock:
                from game.state import load_match_state, save_match_state as _save
                from game.simulation import run_simulation
                from utils.rate_limit import debouncer
                m = await load_match_state(match_id)
                if not m or m.state != "READY_CHECK":
                    return  # Already simulated or cancelled
                try:
                    m.state = "SIMULATING"
                    m.team_a.is_ready = True
                    m.team_b.is_ready = True
                    await _save(m)

                    try:
                        result_text = await run_simulation(m, bot=bot)  # async, returns str
                    except Exception as sim_e:
                        logger.error(f"Auto-ready live simulation error for {match_id}: {sim_e}", exc_info=True)
                        m.state = "READY_CHECK"
                        m.team_a.is_ready = False
                        m.team_b.is_ready = False
                        await _save(m)
                        return

                    m.state = "FINISHED"
                    m.finished_at = time.time()
                    await _save(m)

                    debouncer.cancel_updates(chat_id, m.draft_message_id)
                    msg = f"⏰ *Auto-Ready triggered (5min timeout)*\n\n{result_text}"
                    try:
                        await bot.send_message(chat_id=chat_id, text=msg, parse_mode="Markdown")
                    except Exception:
                        try:
                            await bot.send_message(chat_id=chat_id, text=msg, parse_mode=None)
                        except Exception:
                            pass
                    pinned = getattr(m, 'pinned_message_id', None)
                    if pinned:
                        queue_unpin(chat_id, pinned)

                except Exception as e:
                    logger.error(f"Auto-ready live failed for {match_id}: {e}")


        asyncio.create_task(_auto_ready_live(context.bot, match.match_id, match.chat_id))

        # Draft done — cancel AFK timer (no more turns) and clean terminate lock
        cancel_afk_timer(match.match_id)
        _TERMINATE_LOCKS.pop(match.match_id, None)

        board_text = format_draft_board(match)
        # Final Board Update
        keyboard = [[InlineKeyboardButton("🚀 READY", callback_data=f"ready_{match.match_id}")]]
        
        # Add Swap button as a direct DM deep-link (each team gets 1 swap)
        a_swaps = getattr(match.team_a, 'swaps_used', 0)
        b_swaps = getattr(match.team_b, 'swaps_used', 0)
        if a_swaps < 1 or b_swaps < 1:
            bot_uname = context.bot.username
            swap_url = f"https://t.me/{bot_uname}?start=swap_{match.match_id}"
            keyboard.append([InlineKeyboardButton("🔀 Swap Positions (1 Left)", url=swap_url)])
        banner = await get_banner_for_match(match)
        await update_draft_message(update, context, match, f"{format_draft_board(match, include_turn=False)}\n\n✅ <b>Draft Complete!</b> Waiting for Ready...", keyboard, media=banner)
        return

    # Switch Turn — save=False avoids double MongoDB write; update_draft_message persists state
    await switch_turn(match, save=False)

    # ── CRITICAL: reset AFK BEFORE the Telegram API call ──────────────────
    # If Telegram rate-limits us for 10-18s, the outgoing player's AFK task
    # would fire, load the old turn from DB (not saved yet), and forfeit them
    # unjustly. Resetting here cancels the old task and fire-and-forget saves
    # the new turn to DB immediately — so any concurrent AFK check sees the
    # updated turn and exits cleanly.
    _reset_afk_timer(match, context.bot, match.chat_id)

    # Update Board for Next Turn (Restore Draw Button, Terminate Button and Banner)
    board_text = format_draft_board(match)
    keyboard = _make_draw_keyboard(match)
    banner = await get_banner_for_match(match)
    await update_draft_message(update, context, match, board_text, keyboard, media=banner)


async def handle_redraw(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match):
    current_team = match.team_a if match.team_a.owner_id == match.current_turn else match.team_b
    
    if current_team.redraws_remaining > 0:
        current_team.redraws_remaining -= 1
        
        # Permanent Discard Logic
        if match.pending_player_id:
            if match.pending_player_id in match.draft_pool:
                match.draft_pool.remove(match.pending_player_id)
                match.draft_pool_removed.append(match.pending_player_id)  # Delta tracking
            match.pending_player_id = None
        
        # Switch Turn
        await switch_turn(match)

        # Reset AFK before slow API call (same race condition fix as handle_assign)
        _reset_afk_timer(match, context.bot, match.chat_id)

        # Update Board (Restore Banner)
        board_text = format_draft_board(match)
        keyboard = _make_draw_keyboard(match)
        banner = await get_banner_for_match(match)
        import html as _html
        name_safe = _html.escape(current_team.owner_name or "Player")
        await update_draft_message(update, context, match, f"{board_text}\n\n⏩ <b>{name_safe} Skipped!</b> Turn Consumed.", keyboard, media=banner)

        
    else:
        try:
            await update.callback_query.answer("No skips left!", show_alert=True)
        except: pass

async def handle_replace_start(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match):
    current_team = match.team_a if match.team_a.owner_id == match.current_turn else match.team_b
    if current_team.replacements_remaining <= 0:
        try:
            await update.callback_query.answer("No replacements left!", show_alert=True)
        except: pass
        return

    # Check if we have a pending player (should be there)
    if not match.pending_player_id:
        try:
            await update.callback_query.answer("No player drawn!", show_alert=True)
        except: pass
        return

    # Get Player Data
    player = await get_player(match.pending_player_id)
    if not player:
        try:
            await update.callback_query.answer("Player data not found!", show_alert=True)
        except: pass
        return


    import html as _html
    p_name_safe = _html.escape(player.get('name', 'Player'))
    card_caption = f"♻️ <b>Replacing Player</b>\nNew Player: <b>{p_name_safe}</b>\n\nSelect a position to replace:"


    
    keyboard = []
    
    # Show active filled positions
    if match.mode == "FIFA":
        active_positions = POSITIONS_FIFA
    elif "WWE" in match.mode:
        active_positions = POSITIONS_WWE
    elif "Test" in match.mode:
        active_positions = POSITIONS_TEST
    elif match.mode in ("PKL", "Kabaddi"):
        active_positions = POSITIONS_PKL
    else:
        active_positions = POSITIONS_T20
        
    row = []
    for pos in active_positions:
        if current_team.slots.get(pos):
             # Filled -> Eligible for replace
             # Show who is currently there? "Pos: PlayerName"
             current_p = current_team.slots.get(pos)
             btn_text = f"🔴 {pos}: {current_p.name}"
             row.append(InlineKeyboardButton(btn_text, callback_data=f"replace_exec_{match.match_id}|{pos}"))

        if len(row) == 1:  # 1 per row for readability since names can be long
             keyboard.append(row)
             row = []
    if row: keyboard.append(row)

    # Cancel Button
    keyboard.append([InlineKeyboardButton("🔙 Cancel", callback_data=f"replace_cancel_{match.match_id}")])

    # Get player image — URL first (href-ready), fall back to file_id
    if match.mode == "FIFA":
        custom_url = player.get("fifa_image_url") or player.get("image_url")
        if custom_url and str(custom_url).startswith("http") and "ratings-images-prod.pulse.ea.com" not in str(custom_url):
            media = custom_url
        else:
            media = (player.get("image_file_id") or player.get("fifa_image_url") or
                     player.get("image_url") or DRAFT_BANNER_FIFA)
    elif "WWE" in match.mode:
        media = (player.get("wwe_image_url") or player.get("image_url") or
                 player.get("image_file_id") or DRAFT_BANNER_WWE)
    elif match.mode == "Test":
        media = (player.get("test_image_url") or player.get("image_url") or
                 player.get("image_file_id") or DRAFT_BANNER_TEST)
    elif "IPL" in match.mode:
        media = (player.get("ipl_image_url") or player.get("image_url") or
                 player.get("ipl_image_file_id") or player.get("image_file_id") or DRAFT_BANNER_IPL)
    elif match.mode in ("PKL", "Kabaddi"):
        media = (player.get("cards", {}).get("pkl", {}).get("image") or
                 player.get("pkl_image_url") or player.get("image_url") or
                 player.get("image_file_id") or DRAFT_BANNER_PKL)
    else:  # ODI / International
        media = (player.get("odi_image_url") or player.get("image_url") or
                 player.get("odi_image_file_id") or player.get("image_file_id") or DRAFT_BANNER_ODI)

    # Always synchronous=True for replace so the image always appears immediately
    # (debouncer dedup would strip repeated media; replace must always show the player card)
    await update_draft_message(update, context, match, card_caption, keyboard, media=media, synchronous=True)




async def handle_replace_exec(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match, slot: str):
    current_team = match.team_a if match.team_a.owner_id == match.current_turn else match.team_b
    
    # Validation
    if current_team.replacements_remaining <= 0:
        try:
            await update.callback_query.answer("No replacements left!", show_alert=True)
        except: pass
        return
        
    old_player = current_team.slots.get(slot)
    if not old_player:
        try:
            await update.callback_query.answer("Slot is empty! Cannot replace.", show_alert=True)
        except: pass
        return
        
    new_player_data = await get_player(match.pending_player_id)
    if not new_player_data:
        try:
             await update.callback_query.answer("Error: Pending player lost. Please redraw.", show_alert=True)
             # Should probably reset state or redraw?
        except: pass
        return
    
    import dataclasses
    known_fields = {f.name for f in dataclasses.fields(Player)}
    filtered_data = {k: v for k, v in new_player_data.items() if k in known_fields}
    
    new_player = Player(**filtered_data)
    
    # Execute Replace

    current_team.slots[slot] = new_player
    current_team.replacements_remaining -= 1

    # REMOVE OLD PENDING FROM POOL (The new player)
    if match.pending_player_id in match.draft_pool:
        match.draft_pool.remove(match.pending_player_id)
        match.draft_pool_removed.append(match.pending_player_id)  # Delta tracking
    
    match.pending_player_id = None
    
    # Switch Turn — save=False avoids double write; _reset_afk_timer persists state in background
    await switch_turn(match, save=False)
    
    # Reset AFK before slow API call (same race condition fix as handle_assign)
    _reset_afk_timer(match, context.bot, match.chat_id)

    
    # Update Board
    board_text = format_draft_board(match)
    keyboard = _make_draw_keyboard(match)
    
    import html as _h
    c_name = _h.escape(current_team.owner_name or "Player")
    old_p_name = _h.escape(old_player.name or "Player")
    new_p_name = _h.escape(new_player.name or "Player")
    banner = await get_banner_for_match(match)
    await update_draft_message(update, context, match, f"{board_text}\n\n♻️ {c_name} replaced {old_p_name} with {new_p_name}!", keyboard, media=banner)

async def handle_replace_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE, match: Match):
    """Cancel replace: go back to the assign screen for the already-drawn player."""
    try:
        await update.callback_query.answer("↩️ Replace cancelled.", show_alert=False)
    except Exception:
        pass

    # CRITICAL: replace_start used synchronous=True which bypassed the debouncer.
    # This means debouncer.last_state still holds the original draw-screen state.
    # When handle_draw sends the same state again, dedup fires → nothing happens.
    # Fix: wipe the cached last_state for this message so the debouncer is forced to re-send.
    if match.draft_message_id:
        key = f"{match.chat_id}_{match.draft_message_id}"
        debouncer.last_state.pop(key, None)

    # Re-render the drawn player's assign screen using synchronous=True to guarantee it appears
    # (pending_player_id is still set — player is not lost)
    await handle_draw(update, context, match, synchronous=True)


async def handle_terminate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Handle 🏳️ Terminate button click during draft.
    Both match participants must click to terminate.
    Non-participants cannot click.
    """
    query = update.callback_query
    data = query.data
    # data format: terminate|{match_id}
    parts = data.split("|")
    if len(parts) < 2:
        return
    match_id = parts[1]

    # Concurrency check with ongoing draft move (draw, assign, redraw, replace)
    if match_id in PROCESSING_LOCKS:
        try:
            await query.answer("⏳ Match action in progress... please wait.", show_alert=False)
        except Exception:
            pass
        return

    user_id = query.from_user.id
    _loop_now = asyncio.get_event_loop().time()
    if _loop_now - _USER_CLICK_TIMES.get(user_id, 0) < _TERMINATE_COOLDOWN:
        try:
            await query.answer("⏳ Please wait before clicking terminate again.", show_alert=False)
        except Exception:
            pass
        return
    _record_user_click(user_id, _loop_now)

    lock = _get_terminate_lock(match_id)
    async with lock:
        match = await load_match_state(match_id)
        if not match or match.state != "DRAFTING":
            try:
                await query.answer("⚠️ This match is no longer in the draft phase.", show_alert=True)
            except Exception:
                pass
            return

        p_a = int(getattr(match.team_a, 'owner_id', 0) or 0) if getattr(match, 'team_a', None) else 0
        p_b = int(getattr(match.team_b, 'owner_id', 0) or 0) if getattr(match, 'team_b', None) else 0
        if user_id not in (p_a, p_b):
            await safe_answer_unauthorized(query, "⛔ Only match participants can vote to terminate!")
            return

        if not hasattr(match, 'terminate_votes') or match.terminate_votes is None:
            match.terminate_votes = []

        now = time.time()
        req_time = getattr(match, 'terminate_requested_at', 0.0) or 0.0

        # ── #3: 60-Second Auto-Expiry (TTL) ──────────────────────────────────
        if match.terminate_votes and (now - req_time > 60):
            match.terminate_votes = []
            match.terminate_requested_at = 0.0

        # ── #2: Click to Retract / Cancel vote (Toggle) ──────────────────────
        if user_id in match.terminate_votes:
            match.terminate_votes.remove(user_id)
            if not match.terminate_votes:
                match.terminate_requested_at = 0.0
            await save_match_state(match)
            await _refresh_draft_ui_for_terminate(update, context, match)
            try:
                await query.answer("↩️ You cancelled your vote to terminate (0/2).", show_alert=True)
            except Exception:
                pass
            return

        # First vote in this session: set the timestamp
        if not match.terminate_votes:
            match.terminate_requested_at = now

        if user_id not in match.terminate_votes:
            match.terminate_votes.append(user_id)

        if len(match.terminate_votes) < 2:
            # 1 vote registered
            await save_match_state(match)
            await _refresh_draft_ui_for_terminate(update, context, match)
            try:
                await query.answer("🏳️ Vote recorded (1/2). Opponent has 60s to agree, or click again to cancel.", show_alert=True)
            except Exception:
                pass
        else:
            # Both players voted (2/2) -> Terminate match with mutual agreement
            cancel_afk_timer(match.match_id)

            match.state = "FINISHED"
            match.finished_at = time.time()
            await save_match_state(match)
            evict_match_cache(match_id)
            _TERMINATE_LOCKS.pop(match_id, None)

            from utils.rate_limit import debouncer
            debouncer.cancel_updates(match.chat_id, match.draft_message_id)

            from database import get_db
            try:
                db = get_db()
                await db.matches.delete_one({"match_id": match_id})
            except Exception:
                pass

            if getattr(match, 'pinned_message_id', None):
                queue_unpin(match.chat_id, match.pinned_message_id)

            term_text = (
                "🏳️ <b>Match Terminated</b>\n\n"
                "Both players agreed to end the match early by mutual agreement.\n"
                "<i>No stats or coins recorded.</i>"
            )
            try:
                await query.edit_message_caption(caption=term_text, reply_markup=None, parse_mode="HTML")
            except Exception:
                try:
                    await query.edit_message_text(text=term_text, reply_markup=None, parse_mode="HTML")
                except Exception:
                    try:
                        await context.bot.edit_message_caption(
                            chat_id=match.chat_id,
                            message_id=match.draft_message_id,
                            caption=term_text,
                            reply_markup=None,
                            parse_mode="HTML"
                        )
                    except Exception:
                        pass
            try:
                await query.answer("🏳️ Match terminated by mutual agreement.", show_alert=False)
            except Exception:
                pass




