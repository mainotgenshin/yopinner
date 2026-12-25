import time
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import ContextTypes
from database import get_db
from telegram.helpers import escape_markdown
import html
from utils.rate_limit import safe_answer_unauthorized

_PROFILE_CLICK_TIMES: dict = {}

def _check_profile_click(user_id: int, debounce_secs: float = 1.0) -> bool:
    now = time.time()
    if now - _PROFILE_CLICK_TIMES.get(user_id, 0) < debounce_secs:
        return False
    _PROFILE_CLICK_TIMES[user_id] = now
    if len(_PROFILE_CLICK_TIMES) > 200:
        cutoff = now - 60
        for k in list(_PROFILE_CLICK_TIMES.keys()):
            if _PROFILE_CLICK_TIMES[k] < cutoff:
                _PROFILE_CLICK_TIMES.pop(k, None)
    return True

def esc(t):
    return escape_markdown(str(t), version=1)

def _profile_kb(user_id: int) -> InlineKeyboardMarkup:
    """Inline keyboard for profile — Achievements button."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🏅 Achievements", callback_data=f"profile_ach|{user_id}")
    ]])

async def _build_profile_data(user_id: int, name: str) -> dict:
    from database import get_user_stats
    stats = await get_user_stats(user_id)

    if not stats:
        stats = {
            "total_matches": 0,
            "wins": 0,
            "losses": 0,
            "draws": 0,
            "recent_results": []
        }

    wins = stats.get('wins', 0)
    losses = stats.get('losses', 0)
    draws = stats.get('draws', 0)
    total_matches = stats.get('total_matches', 0)
    current_streak = stats.get('current_streak', 0)
    best_streak = stats.get('best_streak', 0)
    joined_at = stats.get('joined_at')

    recent = list(stats.get('recent_results', []))
    recent.reverse()
    last_5 = recent[:5]

    # Format recent form (🟢 win, 🔴 loss, ⚪ draw)
    FORM_EMOJI = {"W": "🟢", "L": "🔴", "D": "⚪️"}
    if last_5:
        form_str = " ".join([FORM_EMOJI.get(str(r).upper(), "⚪️") for r in last_5])
    else:
        form_str = "—"

    win_rate = 0.0
    if total_matches > 0:
        win_rate = (wins / total_matches) * 100

    # Format join date
    if joined_at:
        try:
            from datetime import datetime, timezone
            if isinstance(joined_at, (int, float)):
                dt = datetime.fromtimestamp(joined_at, tz=timezone.utc)
            else:
                dt = joined_at
            joined_str = dt.strftime("%d %b %Y")
        except Exception:
            joined_str = "—"
    else:
        joined_str = "—"

    # Get global rank
    rank = None
    try:
        from handlers.standings import _get_user_rank
        rank, _ = await _get_user_rank(user_id, "overall")
    except Exception:
        pass

    name_html = html.escape(name or "Player")
    if rank:
        rank_icon = "🏆" if rank <= 3 else "🎖"
        rank_str = f"{rank_icon} <b>#{rank} Global</b>"
    else:
        rank_str = "<b>Unranked</b>"

    # Ranked & EXP Progression
    ranked_rp = stats.get("ranked_rp", 0)
    peak_rp = stats.get("peak_rp", ranked_rp)
    level = stats.get("level", 1)
    current_exp = stats.get("current_exp", 0)

    from database import get_rank_tier, get_next_rank_tier, exp_required_for_next_level
    tier_name, tier_emoji, min_rp, max_rp, tier_badge = get_rank_tier(ranked_rp)
    peak_tier_name, peak_tier_emoji, _, _, _ = get_rank_tier(peak_rp)
    next_info = get_next_rank_tier(ranked_rp)
    exp_req = exp_required_for_next_level(level)

    # EXP progress bar (7 segments)
    bar_len = 7
    if exp_req > 0:
        filled_blocks = min(bar_len, max(0, int((current_exp / exp_req) * bar_len)))
    else:
        filled_blocks = bar_len
    exp_bar = "▰" * filled_blocks + "▱" * (bar_len - filled_blocks)

    if next_info:
        next_name = next_info[0]
        rp_needed = max(0, next_info[2] - ranked_rp)
        next_str = f"<code>{rp_needed:,} RP</code> needed for <b>{next_name}</b>"
    else:
        next_str = "<b>Max Rank Reached!</b>"

    body_html = (
        f"◈ <b>{name_html}</b> ◈\n"
        "────────────────────────────\n"
        f"› <b>ʀᴀɴᴋ</b>   : {rank_str}\n"
        f"› <b>ᴊᴏɪɴ</b>   : {joined_str}\n"
        "────────────────────────────\n"
        "▸ <b>ʀᴀɴᴋᴇᴅ ᴘʀᴏɢʀᴇꜱꜱɪᴏɴ</b>\n"
        f"• Level    : <b>{level:02d}</b>  [{exp_bar}] {current_exp:,}/{exp_req:,} EXP\n"
        f"• Tier     : {tier_emoji} <b>{tier_name}</b> (<code>{ranked_rp:,} RP</code>)\n"
        f"• Next     : {next_str}\n"
        f"• Peak     : {peak_tier_emoji} <b>{peak_tier_name}</b>\n"
        "────────────────────────────\n"
        "▸ <b>ᴍᴀᴛᴄʜ ꜱᴛᴀᴛɪꜱᴛɪᴄꜱ</b>\n"
        f"• Total    : <b>{total_matches}</b> Matches (<b>{win_rate:.1f}%</b> Win Rate)\n"
        f"• Record   : <b>{wins:02d}</b>W │ <b>{losses:02d}</b>L │ <b>{draws:02d}</b>D\n"
        f"• Streak   : 🔥 <b>{current_streak:02d}</b> Current │ <b>{best_streak:02d}</b> Best\n"
        f"• Form     : {form_str}\n"
        "────────────────────────────"
    )

    image_url = None
    image_fid = None
    href_text = None
    full_caption = None

    # Show favorite card image if available (only image preview/photo, no duplicate text)
    try:
        from database import get_fav_card, get_player, get_edition_card, _get_card_image, _get_card_image_url
        fav = await get_fav_card(user_id)
        if fav:
            ed_id = fav.get("edition_id")
            if ed_id:
                ed_doc = await get_edition_card(ed_id)
                ed_url = (ed_doc or {}).get("image_url") or ""
                if ed_url and str(ed_url).startswith("http"):
                    image_url = ed_url
                    image_fid = None
            if not image_url and not image_fid:
                player_doc = await get_player(fav["player_id"])
                if player_doc:
                    fmt = fav["format"]
                    image_url = _get_card_image_url(player_doc, fmt)
                    image_fid = _get_card_image(player_doc, fmt)

            if image_url:
                href_text = f'<a href="{image_url}">&#8205;</a>' + body_html
            full_caption = body_html
    except Exception:
        pass

    return {
        "body_html": body_html,
        "href_text": href_text,
        "full_caption": full_caption or body_html,
        "image_url": image_url,
        "image_fid": image_fid,
    }


async def handle_profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    user_id = user.id
    if not _check_profile_click(user_id, 2.0):
        return
    name = user.first_name

    data = await _build_profile_data(user_id, name)
    kb = _profile_kb(user_id)

    if data["image_url"]:
        try:
            await update.effective_message.reply_text(
                data["href_text"],
                parse_mode="HTML",
                disable_web_page_preview=False,
                reply_markup=kb
            )
            return
        except Exception:
            pass

    if data["image_fid"]:
        try:
            await update.effective_message.reply_photo(
                photo=data["image_fid"],
                caption=data["full_caption"],
                parse_mode="HTML",
                reply_markup=kb
            )
            return
        except Exception:
            pass

    try:
        await update.effective_message.reply_text(data["body_html"], parse_mode="HTML", reply_markup=kb)
    except Exception:
        try:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=data["body_html"],
                parse_mode="HTML",
                reply_markup=kb
            )
        except Exception:
            pass


async def cb_profile_achievements(update, context):
    """Callback: show achievements for the user who owns the profile."""
    query = update.callback_query
    _, owner_id_str = query.data.split("|")
    viewer_id = query.from_user.id
    try:
        owner_id = int(owner_id_str)
        if owner_id in (1087968824, 777000):
            owner_id = viewer_id
    except (ValueError, TypeError):
        owner_id = viewer_id

    if viewer_id != owner_id:
        await safe_answer_unauthorized(query, "⛔ You can only view your own achievements.")
        return

    if not _check_profile_click(viewer_id, 1.0):
        await query.answer()
        return

    await query.answer()
    from database import get_achievements
    achievements = await get_achievements(owner_id)

    if not achievements:
        text = "🏅 <b>Your Achievements</b>\n━━━━━━━━━━━━━━━━━━\n<i>No achievements yet. Keep playing!</i>\n━━━━━━━━━━━━━━━━━━"
    else:
        lines = ["🏅 <b>Your Achievements</b>", "━━━━━━━━━━━━━━━━━━"]
        for i, ach in enumerate(achievements, 1):
            lines.append(f"<code>{i}.</code> {html.escape(str(ach))}")
        lines.append("━━━━━━━━━━━━━━━━━━")
        text = "\n".join(lines)

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("◀️ Back", callback_data=f"profile_back|{owner_id}")
    ]])

    try:
        if query.message.photo:
            await query.edit_message_caption(caption=text, parse_mode="HTML", reply_markup=kb)
        else:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as e:
        import logging
        if "message is not modified" not in str(e).lower():
            logging.getLogger(__name__).warning(f"cb_profile_achievements edit error: {e}")


async def cb_profile_back(update, context):
    """Callback: go back to main profile view."""
    query = update.callback_query
    _, owner_id_str = query.data.split("|")
    viewer_id = query.from_user.id
    try:
        owner_id = int(owner_id_str)
        if owner_id in (1087968824, 777000):
            owner_id = viewer_id
    except (ValueError, TypeError):
        owner_id = viewer_id

    if viewer_id != owner_id:
        await safe_answer_unauthorized(query, "⛔ Not your profile.")
        return

    if not _check_profile_click(viewer_id, 1.0):
        await query.answer()
        return

    await query.answer()
    name = query.from_user.first_name
    data = await _build_profile_data(owner_id, name)
    kb = _profile_kb(owner_id)

    try:
        if query.message.photo:
            caption = data["full_caption"] if data["full_caption"] else data["body_html"]
            await query.edit_message_caption(caption=caption, parse_mode="HTML", reply_markup=kb)
        else:
            text_to_show = data["href_text"] if data["href_text"] else data["body_html"]
            await query.edit_message_text(
                text=text_to_show,
                parse_mode="HTML",
                disable_web_page_preview=False,
                reply_markup=kb
            )
    except Exception as e:
        import logging
        if "message is not modified" not in str(e).lower():
            logging.getLogger(__name__).warning(f"cb_profile_back edit error: {e}")
