# main.py
import logging
import time
import asyncio

# MONKEYPATCH: Fix for Windows Timezone issues with APScheduler
import pytz
import apscheduler.util

# Force UTC for everything
apscheduler.util.get_localzone = lambda: pytz.utc

# Bypass the "Only timezones from the pytz library are supported" check
# by replacing the validator function entirely
def fixed_astimezone(timezone):
    return pytz.utc

apscheduler.util.astimezone = fixed_astimezone

from telegram import Update
from telegram.ext import (
    ApplicationBuilder, ContextTypes, CommandHandler, CallbackQueryHandler,
    AIORateLimiter, TypeHandler, ApplicationHandlerStop, filters
)
from config import BOT_TOKEN
from database import init_db
from handlers.admin import add_player, map_api, remove_player, get_player_stats, reset_matches
from handlers.challenge import challenge_ipl, challenge_odi, challenge_test, challenge_fifa, challenge_wwe, handle_join, handle_mode_pick_callback
from handlers.draft import handle_draft_callback
from handlers.ready import handle_ready
from handlers.bbet import handle_bbet

async def global_ban_filter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Intercepts all updates from banned users before any command or callback can run."""
    user = update.effective_user
    if not user:
        return
    from database import is_user_banned
    if await is_user_banned(user.id):
        if update.callback_query:
            try:
                await update.callback_query.answer("⛔ You are banned from using this bot.", show_alert=True)
            except Exception:
                pass
        elif update.effective_message and update.effective_message.text and update.effective_message.text.startswith('/'):
            try:
                await update.effective_message.reply_text("⛔ You are banned from using this bot.")
            except Exception:
                pass
        raise ApplicationHandlerStop

_RECOGNIZED_COMMANDS = {
    "start", "help", "challenge", "challengeipl", "challengeodi", "challengetest",
    "challengefifa", "challengewwe", "challengepkl", "challenge_ipl", "challenge_odi",
    "challenge_intl", "challenge_test", "challenge_fifa", "challenge_wwe", "challenge_pkl",
    "c", "draft", "myprofile", "profile", "standings", "pack", "inventory", "mycards",
    "viewcard", "trade_card", "quest", "ggive", "multi_sell", "bbet", "checkin", "sort",
    "collections", "collection", "stats", "reset_matches", "check", "mod", "unmod",
    "modrm", "mods", "changecap", "changewk", "changetop", "changemiddle", "changedefence",
    "changepacer", "changespinner", "changeallrounder", "changefinisher", "changefielder",
    "setstats", "fix_roles", "migrate_roles", "add_role", "rem_role", "nonrolefix",
    "run_fix_now", "revert", "add_playeripl", "add_roleipl", "rem_roleipl", "removeipl",
    "add_playertest", "add_roletest", "rem_roletest", "rem_playerodi", "rem_playertest",
    "update_image", "enable_ipl", "disable_ipl", "clearcache", "update_imagefifa",
    "add_playerfifa", "addplayerfifa", "removeplayerfifa", "add_playerwwe", "addplayerwwe",
    "remove_playerwwe", "removeplayerwwe", "update_imagewwe", "add_playerpkl", "rem_playerpkl",
    "update_imagepkl", "updateimagepkl", "addplayer", "add_player", "remove_player",
    "broadcast", "banner", "add_card", "update_card", "remove_card", "rem_card", "gift", "gift_pack", "add_packall",
    "bban", "unbban", "botstatus", "add_achievement", "rem_achievement", "map_api",
    "mini_cric", "minicric", "mini_cric_cancel", "minicric_cancel", "end", "refresh", "mc_refresh", "mini_cric_refresh", "minicric_refresh", "enable", "disable", "offer", "share", "referrals", "create", "drop", "editionlist", "addplayercard", "takeplayercard", "add_offer", "remove_offer", "add_rolefifa",
    "challengeintl", "removeplayer"
}
_UNRECOGNIZED_COMMANDS: set = set()


# ── Draft-Only Mode & Moderator Controls ─────────────────────────────────────
_DRAFT_ONLY_CHATS: set = set()

async def global_draft_only_filter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Enforces draft_only mode for groups where it is enabled.
    In such groups, only challenges, mini cricket, and trades work.
    All other commands are silently ignored (0 API calls).
    """
    chat = update.effective_chat
    if not chat or chat.type == "private":
        return
    if chat.id not in _DRAFT_ONLY_CHATS:
        return
    msg = update.effective_message
    if not msg or not msg.text or not msg.text.startswith('/'):
        return
    cmd = msg.text.split()[0].lstrip('/').split('@')[0].lower()
    ALLOWED_DRAFT_ONLY = {
        'c', 'challenge', 'challengeipl', 'challengeodi', 'challengeintl',
        'challengetest', 'challengefifa', 'challengewwe', 'challengepkl',
        'challenge_ipl', 'challenge_odi', 'challenge_intl', 'challenge_test',
        'challenge_fifa', 'challenge_wwe', 'challenge_pkl',
        'draft',
        'mini_cric', 'minicric', 'mini_cric_cancel', 'minicric_cancel',
        'mini_cric_refresh', 'minicric_refresh', 'refresh', 'end',
        'trade_card',
        'enable', 'disable', 'enable_draft_only', 'disable_draft_only'
    }
    if cmd in ALLOWED_DRAFT_ONLY:
        return
    user = update.effective_user
    if user:
        from utils.permissions import can_manage_bot
        if await can_manage_bot(user.id):
            return
    raise ApplicationHandlerStop

async def is_group_admin_or_bot_mod(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user or chat.type == "private":
        return False
    from utils.permissions import can_manage_bot
    if await can_manage_bot(user.id):
        return True
    try:
        member = await context.bot.get_chat_member(chat_id=chat.id, user_id=user.id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False

async def enable_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    sub = args[0].lower() if args else ""
    if sub in ("draft_only", "draftonly"):
        if update.effective_chat.type == "private":
            await update.effective_message.reply_text("ℹ️ Draft-only mode can only be enabled inside groups.")
            return
        if not await is_group_admin_or_bot_mod(update, context):
            return
        chat_id = update.effective_chat.id
        _DRAFT_ONLY_CHATS.add(chat_id)
        from database import get_db
        await get_db().chats.update_one({"chat_id": chat_id}, {"$set": {"draft_only": True}}, upsert=True)
        await update.effective_message.reply_text(
            "✅ *Draft-only mode ENABLED.*\n\n"
            "In this group, only match challenges, mini cricket, and trades will work. "
            "All other commands work in bot DM.",
            parse_mode="Markdown"
        )
    elif sub == "ipl":
        from utils.permissions import check_admin
        if not await check_admin(update): return
        from handlers.admin import enable_ipl_command
        await enable_ipl_command(update, context)
    else:
        from utils.permissions import can_manage_bot
        if await can_manage_bot(update.effective_user.id):
            await update.effective_message.reply_text("Usage:\n`/enable draft_only`\n`/enable ipl`", parse_mode="Markdown")

async def disable_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    sub = args[0].lower() if args else ""
    if sub in ("draft_only", "draftonly"):
        if update.effective_chat.type == "private":
            await update.effective_message.reply_text("ℹ️ Draft-only mode can only be toggled inside groups.")
            return
        if not await is_group_admin_or_bot_mod(update, context):
            return
        chat_id = update.effective_chat.id
        _DRAFT_ONLY_CHATS.discard(chat_id)
        from database import get_db
        await get_db().chats.update_one({"chat_id": chat_id}, {"$set": {"draft_only": False}}, upsert=True)
        await update.effective_message.reply_text(
            "⛔ *Draft-only mode DISABLED.*\nAll commands are now active in this group.",
            parse_mode="Markdown"
        )
    elif sub == "ipl":
        from utils.permissions import check_admin
        if not await check_admin(update): return
        from handlers.admin import disable_ipl_command
        await disable_ipl_command(update, context)
    else:
        from utils.permissions import can_manage_bot
        if await can_manage_bot(update.effective_user.id):
            await update.effective_message.reply_text("Usage:\n`/disable draft_only`\n`/disable ipl`", parse_mode="Markdown")

async def global_anti_stale_filter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Drops foreign bot commands and replayed commands from before bot restart (older than 30s)."""
    msg = update.effective_message
    if msg and msg.text and msg.text.startswith('/'):
        cmd_token = msg.text.split()[0].lstrip('/')
        target_bot = None
        if '@' in cmd_token:
            cmd_name, target_bot = cmd_token.split('@', 1)
        else:
            cmd_name = cmd_token
        cmd_name = cmd_name.lower()

        # 1. Silently ignore commands targeted at other bots (e.g. /claim@OtherBot)
        if target_bot:
            bot_username = getattr(context.bot, "username", None)
            if bot_username and target_bot.lower() != bot_username.lower():
                raise ApplicationHandlerStop

        # 2. Silently ignore foreign bot commands (e.g. /claim, /extend, /qrand) without log spam
        if cmd_name not in _RECOGNIZED_COMMANDS:
            if cmd_name in _UNRECOGNIZED_COMMANDS:
                raise ApplicationHandlerStop
            is_registered = False
            try:
                for handlers_list in context.application.handlers.values():
                    for h in handlers_list:
                        if hasattr(h, "commands") and cmd_name in h.commands:
                            is_registered = True
                            _RECOGNIZED_COMMANDS.add(cmd_name)
                            break
                    if is_registered:
                        break
            except Exception:
                pass

            if not is_registered:
                _UNRECOGNIZED_COMMANDS.add(cmd_name)
                raise ApplicationHandlerStop

        # 3. Drop stale commands replayed upon bot restart (> 30s old)
        try:
            msg_age = time.time() - msg.date.timestamp()
            if msg_age > 30:
                logging.getLogger(__name__).debug(
                    f"Anti-stale: dropped '{cmd_name}' from "
                    f"{update.effective_user.id if update.effective_user else 'unknown'} "
                    f"(age={msg_age:.0f}s > 30s)"
                )
                raise ApplicationHandlerStop
        except ApplicationHandlerStop:
            raise
        except Exception:
            pass



logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
# Suppress noisy httpx request logs (fires on every API call — hundreds/hour)
logging.getLogger("httpx").setLevel(logging.WARNING)

def wrap_admin_logging(handler_func, action_name):
    """Wraps admin handlers to log their actions to the admin log channel/group."""
    from config import ADMIN_LOG_GROUP_ID
    import asyncio
    import logging
    
    logger = logging.getLogger(__name__)

    async def logged_handler(update, context):
        if not update.effective_user:
            return
        from database import is_user_banned
        if await is_user_banned(update.effective_user.id):
            return
        from utils.permissions import can_manage_bot
        if not await can_manage_bot(update.effective_user.id):
            return  # Silent drop for non-admins (0 API calls)
        res = await handler_func(update, context)

        
        # Only log if log group is configured and sender is authenticated admin
        if ADMIN_LOG_GROUP_ID and update.effective_user and update.message and update.message.text:
            async def _send_log():
                try:
                    from utils.permissions import check_admin
                    if not await check_admin(update):
                        return
                    
                    user = update.effective_user
                    chat = update.effective_chat
                    user_info = f"{user.first_name} (ID: <code>{user.id}</code>)"
                    if user.username:
                        user_info += f" @{user.username}"
                    
                    chat_info = "Private DM"
                    if chat and chat.type != "private":
                        chat_info = f"Group: <b>{chat.title}</b> (ID: <code>{chat.id}</code>)"
                        
                    msg = (
                        f"🛠️ <b>Admin Action Log</b>\n\n"
                        f"👤 <b>Admin</b>: {user_info}\n"
                        f"📍 <b>Location</b>: {chat_info}\n"
                        f"📝 <b>Action</b>: {action_name}\n"
                        f"💬 <b>Command</b>: <code>{update.message.text}</code>"
                    )
                    await context.bot.send_message(
                        chat_id=ADMIN_LOG_GROUP_ID,
                        text=msg,
                        parse_mode="HTML"
                    )
                except Exception as e:
                    logger.error(f"Failed to send admin log: {e}")

            asyncio.create_task(_send_log())
        return res
        
    return logged_handler

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from database import save_chat
    chat = update.effective_chat

    # Save group chats for broadcast
    if chat.type != "private":
        await save_chat(chat.id)

    # Handle referral deep-link (/start ref_<user_id>)
    if chat.type == "private" and context.args and context.args[0].startswith("ref_"):
        try:
            ref_id_str = context.args[0].replace("ref_", "").strip()
            referrer_id = int(ref_id_str)
            from database import register_referral
            awarded = await register_referral(update.effective_user.id, referrer_id)
            if awarded:
                await update.effective_message.reply_text(
                    "🎁 *Welcome to Cricket Bot!*\n\n"
                    "You joined via an invite from your friend and received *+50 Card Coins*! 🪙\n"
                    "Complete matches and reach Level 2 to unlock even more rewards!",
                    parse_mode="Markdown"
                )
        except Exception:
            pass

    # Handle deep-link for Swap (DM only)
    if chat.type == "private" and context.args and context.args[0].startswith("swap_"):
        from handlers.swap import handle_swap_dm_start
        await handle_swap_dm_start(update, context)
        return

    # Handle deep-links for card commands — auto-execute in DM
    if chat.type == "private" and context.args:
        raw_arg = context.args[0]
        deep_arg = raw_arg.lower()
        if deep_arg == "pack":
            from handlers.cards import handle_pack
            await handle_pack(update, context)
            return
        elif deep_arg == "offer":
            from handlers.cards import handle_offer
            await handle_offer(update, context)
            return
        elif deep_arg in ("share", "referrals"):
            from handlers.cards import handle_share
            await handle_share(update, context)
            return
        elif deep_arg == "inventory":
            from handlers.cards import handle_inventory
            await handle_inventory(update, context)
            return
        elif deep_arg == "quest":
            from handlers.cards import handle_quest
            await handle_quest(update, context)
            return
        elif deep_arg == "multi_sell":
            await update.effective_message.reply_text(
                "💰 <b>Multi-Sell Cards</b>\n\nUsage:\n  <code>/multi_sell 1-10</code>\n  <code>/multi_sell 1 3 5</code>\n\n<i>Use <code>/mycards</code> first to view your card numbers!</i>",
                parse_mode="HTML"
            )
            return
        elif raw_arg.startswith("vc_"):
            from handlers.cards import handle_viewcard_deeplink
            await handle_viewcard_deeplink(update, context, raw_arg[3:])
            return

    if chat.type == "private":
        # DM — full overview
        await update.effective_message.reply_text(
            "👋 *Welcome to Draft Bot!*\n\n"
            "🎮 *1v1 Tactical Mini-Cricket:*\n"
            "• `/mini_cric [1-5]` — Fast-paced 1v1 tactical cricket in DMs!\n\n"
            "🃏 *Card Collection & Economy:*\n"
            "• `/pack` — Buy card packs (Cricket, FIFA, WWE)\n"
            "• `/inventory` — View & open your packs\n"
            "• `/mycards` — Browse collection & set favorite card\n"
            "• `/viewcard <name>` — Card stats & quick sell\n"
            "• `/quest` — Daily quests for free card coins\n\n"
            "⚔️ *Group Draft Battles:*\n"
            "Add me to any group chat to challenge opponents in IPL, ODI, Test, FIFA, WWE & PKL drafts!\n\n"
            "📊 *Rankings & Info:*\n"
            "• `/myprofile` — Your stats, coins & favorite card\n"
            "• `/standings` — Global draft leaderboard",
            parse_mode="Markdown"
        )
    else:
        # Group — full command list
        await update.effective_message.reply_text(
            "🏏 *Welcome to Draft Bot!* 🏆\n\n"
            "*⚔️ Draft Challenge Modes:*\n"
            "• `/challenge` — Interactive challenge menu\n"
            "• `/challengeipl` — IPL Draft\n"
            "• `/challengeodi` — ODI Draft\n"
            "• `/challengetest` — Test Draft\n"
            "• `/challengefifa` — FIFA Draft\n"
            "• `/challengewwe` — WWE Draft (Men & Women)\n"
            "• `/challengepkl` — Pro Kabaddi Draft\n\n"
            "*🎮 Tactical Mini-Game:*\n"
            "• `/mini_cric [1-5]` — 1v1 tactical cricket match (played in DMs)\n\n"
            "*🎲 Mini-Games & Rewards:*\n"
            "• `/bbet` — Bet match coins on coin tosses\n"
            "• `/checkin` — Daily check-in streak reward\n\n"
            "*🃏 Cards & Store (Use in Bot DM):*\n"
            "• `/pack` · `/inventory` · `/mycards` · `/quest`\n\n"
            "*📊 Leaderboards:*\n"
            "• `/standings` — Global draft leaderboard\n"
            "• `/myprofile` — Your match record & favorite card",
            parse_mode="Markdown"
        )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await start(update, context)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Central router for callbacks."""
    if not update.callback_query:
        return
    query = update.callback_query
    if update.effective_user:
        from database import is_user_banned
        if await is_user_banned(update.effective_user.id):
            from utils.rate_limit import safe_answer_unauthorized
            await safe_answer_unauthorized(query, "⛔ You are banned from using this bot.", cooldown=4.0)
            return
    data = query.data or ""

    try:
        if data.startswith("join_"):
            await handle_join(update, context)
            
        elif data.startswith("draw_") or data.startswith("assign_") or data.startswith("redraw_") or data.startswith("replace_"):
            await handle_draft_callback(update, context)
            
        elif data.startswith("ready_"):
            await handle_ready(update, context)

        elif data.startswith("map_"):
            from handlers.admin import handle_map_stats_callback
            await handle_map_stats_callback(update, context)

        elif data.startswith("view_ipl_"):
            from handlers.admin import handle_view_ipl_callback
            await handle_view_ipl_callback(update, context)

        elif data.startswith("view_odi_"):
            from handlers.admin import handle_view_odi_callback
            await handle_view_odi_callback(update, context)

        elif data.startswith("view_test_"):
            from handlers.admin import handle_view_test_callback
            await handle_view_test_callback(update, context)

        elif data.startswith("gen_odi_"):
            from handlers.admin import handle_gen_odi_callback
            await handle_gen_odi_callback(update, context)

        elif data.startswith("challenge_pick_"):
            await handle_mode_pick_callback(update, context)

        elif data.startswith("wwe_pick_"):
            from handlers.challenge import handle_wwe_pick_callback
            await handle_wwe_pick_callback(update, context)

        elif data.startswith("gen_ipl_"):
            from handlers.admin import handle_gen_ipl_callback
            await handle_gen_ipl_callback(update, context)

        elif data.startswith("chk_"):
            from handlers.admin import handle_check_callback
            await handle_check_callback(update, context)

        elif data.startswith("vstats_"):
            from handlers.admin import handle_view_player_stats_callback
            await handle_view_player_stats_callback(update, context)
        else:
            try:
                await query.answer()
            except Exception:
                pass
    except Exception as e:
        err_msg = str(e).lower()
        if "query is too old" in err_msg:
            logging.getLogger(__name__).debug(f"Ignored expired callback '{data}': {e}")
        else:
            logging.getLogger(__name__).error(f"Error in handle_callback for '{data}': {e}", exc_info=True)
        try:
            await query.answer("⚠️ Action failed or expired.", show_alert=False)
        except Exception:
            pass

async def post_init(application):
    try:
        await application.bot.delete_webhook(drop_pending_updates=True)
        if not getattr(application.bot, "username", None):
            bot_info = await application.bot.get_me()
            application.bot.username = bot_info.username
    except Exception as _wh_e:
        logging.getLogger(__name__).warning(f"delete_webhook/get_me on startup: {_wh_e}")

    from database import init_db, get_db, warmup_card_pools
    await init_db()
    # Pre-warm card pools into memory on startup (0ms cold cache for users)
    try:
        await warmup_card_pools()
    except Exception as _we:
        logging.getLogger(__name__).warning(f"Initial card pool warmup error: {_we}")

    global _DRAFT_ONLY_CHATS
    try:
        db = get_db()
        cursor = db.chats.find({"draft_only": True}, {"chat_id": 1})
        docs = await cursor.to_list(10000)
        _DRAFT_ONLY_CHATS = set(d["chat_id"] for d in docs)
        logging.getLogger(__name__).info(f"Loaded {len(_DRAFT_ONLY_CHATS)} draft-only chats into cache.")
    except Exception as _de:
        logging.getLogger(__name__).warning(f"Error loading draft_only chats: {_de}")

    # Startup recovery: clean up stuck matches and restart timers
    await _startup_recovery(application.bot)

    # Periodic cleanup: expire abandoned trades every 2 minutes
    async def _trade_cleanup_loop():
        from database import expire_old_trades
        _log = logging.getLogger(__name__)
        await asyncio.sleep(60)          # first run after 60s
        while True:
            try:
                count = await expire_old_trades()
                if count:
                    _log.info(f"Expired {count} stale trade(s).")
            except Exception as e:
                _log.warning(f"Trade cleanup error: {e}")
            await asyncio.sleep(120)     # then every 2 minutes
    asyncio.create_task(_trade_cleanup_loop())

    # Periodic Ranked Season transition check (every 1 hour)
    async def _season_check_loop():
        from database import check_and_process_season_transition
        _log = logging.getLogger(__name__)
        await asyncio.sleep(120)  # first run 2 min after boot
        while True:
            try:
                await check_and_process_season_transition(application.bot)
            except Exception as e:
                _log.warning(f"Season transition check error: {e}")
            await asyncio.sleep(3600)  # then check every 1 hour
    asyncio.create_task(_season_check_loop())

    # Background Maintenance Loop (Option 3 unpin batching + pool refresh)
    async def _background_maintenance_loop():
        from handlers.draft import PENDING_UNPINS
        _log = logging.getLogger(__name__)
        _warmup_tick = 0
        await asyncio.sleep(45)  # initial delay after startup
        while True:
            try:
                # 1. Process pending unpins during quiet intervals (Option 3)
                if PENDING_UNPINS:
                    to_unpin = list(PENDING_UNPINS)
                    PENDING_UNPINS.clear()
                    for chat_id, msg_id in to_unpin:
                        try:
                            await application.bot.unpin_chat_message(chat_id=chat_id, message_id=msg_id)
                            await asyncio.sleep(0.5)  # gentle spacing
                        except Exception:
                            pass

                # 2. Periodic garbage collection (~every 30 min) to release freed RAM back to OS
                _gc_tick = getattr(_background_maintenance_loop, '_gc_tick', 0) + 1
                _background_maintenance_loop._gc_tick = _gc_tick
                if _gc_tick >= 30:
                    _background_maintenance_loop._gc_tick = 0
                    import gc
                    gc.collect()

                # 3. Auto-simulate stuck READY_CHECK matches (> 5 minutes in ready check)
                import datetime as _dt
                import time as _time
                _now = _time.time()
                _utc_now = _dt.datetime.utcnow()
                from database import get_db as _get_db
                _db = _get_db()
                ready_cursor = _db.matches.find({
                    "state_data.state": "READY_CHECK",
                    "$or": [
                        {"state_data.draft_completed_at": {"$gt": 0, "$lt": _now - 300}},
                        {"created_at": {"$lt": _now - 600}},
                        {"last_updated": {"$lt": _utc_now - _dt.timedelta(seconds=600)}}
                    ]
                })
                async for rc_doc in ready_cursor:
                    rc_mid = rc_doc.get("match_id", "")
                    if rc_mid:
                        _log.info(f"Background maintenance loop: triggering auto-simulation for stuck match {rc_mid}")
                        asyncio.create_task(_auto_simulate(application.bot, rc_mid))

                # 4. Auto-sweep matches stale/finished for > 30 minutes
                stale_cursor = _db.matches.find({
                    "$or": [
                        {"created_at": {"$lt": _now - 1800}},
                        {"last_updated": {"$lt": _utc_now - _dt.timedelta(seconds=1800)}}
                    ],
                    "state_data.state": {"$nin": ["READY_CHECK", "SIMULATING"]}
                })
                async for stale in stale_cursor:
                    mid     = stale.get("match_id", "")
                    chat_id = stale.get("chat_id")
                    _sd     = stale.get("state_data") or {}
                    pin_id  = _sd.get("pinned_message_id") or stale.get("pinned_message_id") or stale.get("board_message_id")
                    if mid:
                        try:
                            from game.state import evict_match_cache
                            from handlers.ready import _READY_LOCKS
                            _READY_LOCKS.pop(mid, None)
                            evict_match_cache(mid)
                            await _db.matches.delete_one({"match_id": mid})
                            if chat_id and pin_id and _sd.get("state") != "FINISHED":
                                try:
                                    from handlers.draft import queue_unpin
                                    queue_unpin(chat_id, pin_id)
                                except Exception:
                                    pass
                            _log.info(f"Auto-swept stale match {mid} (>30 min old)")
                        except Exception as _se:
                            _log.warning(f"Auto-sweep error for {mid}: {_se}")

            except Exception as e:
                _log.warning(f"Maintenance loop error: {e}")
            await asyncio.sleep(60)

    asyncio.create_task(_background_maintenance_loop())

    # Periodic rate-gate state cleanup (prevents unbounded memory growth)
    from utils.rate_limit import cleanup_chat_rate_state
    asyncio.create_task(cleanup_chat_rate_state())



async def _startup_recovery(bot):
    """On every bot start, scan for stuck matches and:
    - If older than 30min in DRAFTING/READY_CHECK: unpin + delete
    - If in READY_CHECK and draft_completed_at > 5min ago: auto-simulate
    - If < 30min in DRAFTING: restart the 30min abandon timeout
    """
    from database import get_db
    from game.state import load_match_state, save_match_state

    db = get_db()
    now = time.time()
    ABANDON_LIMIT   = 1800  # 30 min
    AUTOREADY_LIMIT = 300   # 5 min

    logger = logging.getLogger(__name__)
    logger.info("Startup recovery: scanning for stuck matches...")

    try:
        # IMPORTANT: save_match() stores all match fields nested inside the
        # 'state_data' sub-document, so the query must use 'state_data.state'.
        # The old query {"state": ...} matched NOTHING because there is no
        # top-level 'state' field — making _startup_recovery completely blind.
        stuck = await db.matches.find(
            {"state_data.state": {"$in": ["DRAFTING", "READY_CHECK"]}}
        ).to_list(length=200)
    except Exception as e:
        logger.error(f"Startup recovery query failed: {e}")
        return

    cleaned = 0
    restarted = 0
    _drafting_idx = 0  # Used to stagger UI refresh messages (avoid rate-limit burst)

    for doc in stuck:
        match_id  = doc.get("match_id")
        chat_id   = doc.get("chat_id")
        sd        = doc.get("state_data", {})  # All match fields live inside state_data
        pinned_id = sd.get("pinned_message_id")
        state     = sd.get("state", "DRAFTING")
        # Use match creation time from match_id (format: ownerid_timestamp)
        try:
            created_at = float(match_id.split("_")[1])
        except Exception:
            created_at = now - ABANDON_LIMIT - 1  # Force cleanup if unparseable

        age = now - created_at
        draft_completed_at = sd.get("draft_completed_at", 0.0)

        if state == "READY_CHECK":
            # Draft complete! Auto-simulate instead of abandoning
            asyncio.create_task(_auto_simulate(bot, match_id))
            restarted += 1

        elif age >= ABANDON_LIMIT:
            # Match is stale in DRAFTING phase — clean it up
            try:
                from handlers.draft import queue_unpin
                if pinned_id:
                    queue_unpin(chat_id, pinned_id)
            except Exception:
                pass
            try:
                await db.matches.delete_one({"match_id": match_id})
            except Exception:
                pass
            cleaned += 1

        else:
            # Match is active — restart AFK forfeit timer if in drafting phase
            if state == "DRAFTING":
                async def _startup_afk_recovery(m_id, b):
                    try:
                        from game.state import load_match_state
                        from handlers.draft import start_forfeit_timer_on_startup
                        m = await load_match_state(m_id)
                        if m:
                            start_forfeit_timer_on_startup(m, b)
                    except Exception:
                        pass
                asyncio.create_task(_startup_afk_recovery(match_id, bot))
                # Refresh the draft UI so players see the correct buttons after restart.
                # Stagger sends by 1.5s per match to avoid hitting Telegram rate limits
                # when there are 30+ concurrent matches.
                asyncio.create_task(_refresh_draft_ui(bot, match_id, delay=_drafting_idx * 1.5))
                _drafting_idx += 1
    logger.info(f"Startup recovery done: {cleaned} cleaned, {restarted} auto-simulating.")


    # ── Expire stale challenges (survived bot restart) ──────────────────
    try:
        from database import get_stale_challenges, delete_pending_challenge, get_db as _gdb
        EXPIRED_TEXT = "⏰ <b>Challenge Expired</b>\nNo one joined in time. Start a new one with /challenge odi or /challengeipl."

        # 1. Immediately expire challenges already older than 2 min
        stale = await get_stale_challenges(expiry_secs=120)
        for ch in stale:
            cid  = ch.get("chat_id")
            mid  = ch.get("message_id")
            oid  = ch.get("owner_id")
            mode = ch.get("mode", "")
            # Atomically claim the DB record — if it's already gone the challenge
            # was accepted while the bot was offline. In that case the message_id
            # now belongs to the live draft board: DO NOT edit it.
            from database import find_and_delete_pending_challenge as _claim
            still_pending = await _claim(oid, mode)
            if not still_pending:
                continue  # Already accepted → skip, protect the draft board
            try:
                await bot.edit_message_caption(chat_id=cid, message_id=mid, caption=EXPIRED_TEXT, parse_mode="HTML")
            except Exception:
                try:
                    await bot.edit_message_text(chat_id=cid, message_id=mid, text=EXPIRED_TEXT, parse_mode="HTML")
                except Exception:
                    pass
            # Throttle: 50ms gap between edits to stay under Telegram's 30 msg/sec limit
            await asyncio.sleep(0.05)
        if stale:
            logger.info(f"Startup recovery: expired {len(stale)} stale challenge(s).")

        # 2. Reschedule expiry for young challenges (<120s) — bot restarted mid-timer
        db2 = _gdb()
        young_cursor = db2.pending_challenges.find({"created_at": {"$gte": now - 120}})
        young = await young_cursor.to_list(length=200)
        for ch in young:
            cid      = ch.get("chat_id")
            mid      = ch.get("message_id")
            oid      = ch.get("owner_id")
            mode     = ch.get("mode", "")
            created  = ch.get("created_at", now)
            remaining = max(5, 120 - (now - created))  # seconds left until expiry

            async def _recover_expire(bot, cid, mid, oid, mode, delay, text=EXPIRED_TEXT):
                await asyncio.sleep(delay)
                # Atomically claim the DB record. If it's already gone, the challenge
                # was accepted while we were sleeping — the message_id is now the live
                # draft board. DO NOT edit it in that case.
                try:
                    from database import find_and_delete_pending_challenge as _claim
                    still_pending = await _claim(oid, mode)
                    if not still_pending:
                        return  # Already accepted → protect the draft board
                except Exception:
                    return  # DB error — safer to skip than to risk wiping a live match
                try:
                    await bot.edit_message_caption(chat_id=cid, message_id=mid, caption=text, parse_mode="HTML")
                except Exception:
                    try:
                        await bot.edit_message_text(chat_id=cid, message_id=mid, text=text, parse_mode="HTML")
                    except Exception:
                        pass

            asyncio.create_task(_recover_expire(bot, cid, mid, oid, mode, remaining))

        if young:
            logger.info(f"Startup recovery: rescheduled expiry for {len(young)} young challenge(s).")

    except Exception as e:
        logger.error(f"Stale challenge cleanup failed: {e}")

    # ── Mini-Cricket Recovery on restart ──
    try:
        from handlers.mini_cric import resume_mini_cric_matches
        await resume_mini_cric_matches(bot)
    except Exception as _mc_err:
        logger.error(f"Mini-cricket recovery error: {_mc_err}")


async def _auto_simulate(bot, match_id: str):
    """Trigger simulation for a READY_CHECK match that timed out."""
    from handlers.ready import _get_ready_lock
    lock = _get_ready_lock(match_id)
    async with lock:
        from game.state import load_match_state, save_match_state
        from game.simulation import run_simulation
        from utils.rate_limit import debouncer

        logger = logging.getLogger(__name__)
        try:
            match = await load_match_state(match_id)
            if not match or match.state != "READY_CHECK":
                return

            match.state = "SIMULATING"
            match.team_a.is_ready = True
            match.team_b.is_ready = True
            await save_match_state(match)

            try:
                result_text = await run_simulation(match, bot=bot)
            except Exception as sim_e:
                logger.error(f"Auto-simulation computation failed for {match_id}: {sim_e}", exc_info=True)
                match.state = "READY_CHECK"
                match.team_a.is_ready = False
                match.team_b.is_ready = False
                await save_match_state(match)
                return

            match.state = "FINISHED"
            match.finished_at = time.time()
            await save_match_state(match)

            # Clean up debouncer state for this match to prevent memory leak
            debouncer.cancel_updates(match.chat_id, match.draft_message_id)

            msg = f"⏰ *Auto-Ready triggered (5min timeout)*\n\n{result_text}"
            try:
                await bot.send_message(
                    chat_id=match.chat_id,
                    text=msg,
                    parse_mode="Markdown"
                )
            except Exception as send_err:
                logger.warning(f"Auto-ready markdown send failed: {send_err}. Retrying as plain text...")
                try:
                    await bot.send_message(
                        chat_id=match.chat_id,
                        text=msg,
                        parse_mode=None
                    )
                except Exception as final_err:
                    logger.error(f"Auto-ready plain text send failed: {final_err}")

            # Queue draft board for background unpin (Option 3: zero quota collision)
            pinned_id = getattr(match, 'pinned_message_id', None)
            if pinned_id:
                from handlers.draft import queue_unpin
                queue_unpin(match.chat_id, pinned_id)

        except Exception as e:
            logger.error(f"Auto-simulate failed for {match_id}: {e}")


async def _refresh_draft_ui(bot, match_id: str, delay: float = 0.0):
    """
    After a bot restart (e.g. Koyeb dyno recycle), re-sends the correct draft
    UI to the group so players are never left with a stale/buttonless message.

    - If pending_player_id exists: re-shows the player card + assign buttons.
    - Otherwise: re-shows the draft board + Draw Player button.

    A new message is always sent (not edited) because the old draft_message_id
    may be stale or show wrong state after restart.
    """
    if delay:
        await asyncio.sleep(delay)

    _logger = logging.getLogger(__name__)

    try:
        import html as _html
        from game.state import load_match_state, save_match_state as _save
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from config import POSITIONS_T20, POSITIONS_TEST, POSITIONS_FIFA, POSITIONS_WWE, POSITIONS_PKL

        match = await load_match_state(match_id)
        if not match or match.state != "DRAFTING":
            return

        current_team = match.team_a if match.team_a.owner_id == match.current_turn else match.team_b

        if match.pending_player_id:
            # Mid-draw state — re-show the drawn player card with assign buttons
            from database import get_player
            p_data = await get_player(match.pending_player_id)
            if not p_data:
                return

            if "Test" in match.mode:
                active_positions = POSITIONS_TEST
            elif match.mode == "FIFA":
                active_positions = POSITIONS_FIFA
            elif "WWE" in match.mode:
                active_positions = POSITIONS_WWE
            elif match.mode in ("PKL", "Kabaddi"):
                active_positions = POSITIONS_PKL
            else:
                active_positions = POSITIONS_T20

            keyboard = []
            row = []
            for pos in active_positions:
                if not current_team.slots.get(pos):
                    row.append(InlineKeyboardButton(f"🟢 {pos}", callback_data=f"assign_{match_id}|{pos}"))
                if len(row) == 2:
                    keyboard.append(row)
                    row = []
            if row:
                keyboard.append(row)

            footer_row = []
            if current_team.redraws_remaining > 0:
                footer_row.append(InlineKeyboardButton(
                    f"🗑 Skip ({current_team.redraws_remaining})",
                    callback_data=f"redraw_{match_id}"
                ))
            if current_team.replacements_remaining > 0 and any(current_team.slots.values()):
                footer_row.append(InlineKeyboardButton(
                    f"♻️ Replace ({current_team.replacements_remaining})",
                    callback_data=f"replace_start_{match_id}"
                ))
            if footer_row:
                keyboard.append(footer_row)

            owner_safe = _html.escape(current_team.owner_name or "Player")
            pname_safe = _html.escape(p_data.get('name', 'Player'))
            text = (
                f"🔄 <b>Bot restarted — resuming your draft!</b>\n\n"
                f"✨ ⚔️ <b>{owner_safe}</b>'s turn\n"
                f"Pulled: <b>{pname_safe}</b>\n"
                f"Assign a position:"
            )
        else:
            # Waiting-to-draw state — re-show the board with Draw Player button
            from handlers.draft import format_draft_board
            board = format_draft_board(match)
            text = f"🔄 <b>Bot restarted — resuming your draft!</b>\n\n{board}"
            keyboard = [[InlineKeyboardButton("🎲 Draw Player", callback_data=f"draw_{match_id}")]]

        reply_markup = InlineKeyboardMarkup(keyboard)

        # Always send a NEW message — don't edit the old stale one
        msg = await bot.send_message(
            chat_id=match.chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML"
        )
        match.draft_message_id = msg.message_id

        # Re-pin so the draft board stays visible
        try:
            await bot.pin_chat_message(
                chat_id=match.chat_id,
                message_id=msg.message_id,
                disable_notification=True
            )
            match.pinned_message_id = msg.message_id
        except Exception:
            pass

        await _save(match)
        _logger.info(f"Startup recovery: refreshed draft UI for match {match_id}")

    except Exception as e:
        _logger.error(f"_refresh_draft_ui failed for match {match_id}: {e}")


if __name__ == '__main__':
    # Build application
    _builder = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .rate_limiter(AIORateLimiter(
            max_retries=3,
            overall_max_rate=30,     # Global: 30/sec Telegram limit
            overall_time_period=1,
            group_max_rate=45,       # Per-chat: 45/min allows edits+answers without false stalls (debouncer handles pacing)
            group_time_period=60,
        ))

        .job_queue(None)
        .connect_timeout(10)         # Fail fast on network issues, don't hang forever
        .read_timeout(20)            # 20s read timeout
        .write_timeout(20)
        .connection_pool_size(16)    # 16 active connections prevents stale idle sockets
        .post_init(post_init)
    )
    if hasattr(_builder, "concurrent_updates"):
        try:
            _builder = _builder.concurrent_updates(True)
        except Exception:
            pass
    application = _builder.build()

    # Handlers
    application.add_handler(TypeHandler(Update, global_anti_stale_filter), group=-3)
    application.add_handler(TypeHandler(Update, global_ban_filter), group=-2)
    application.add_handler(TypeHandler(Update, global_draft_only_filter), group=-1)
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('help', help_command))
    application.add_handler(CommandHandler('enable', enable_command))
    application.add_handler(CommandHandler('disable', disable_command))

    # Mini-Cricket Commands (Registered with start/help)
    from handlers.mini_cric import (
        handle_mini_cric,
        handle_mini_cric_cancel,
        handle_mini_cric_end,
        handle_mini_cric_refresh,
    )
    application.add_handler(CommandHandler('mini_cric',        handle_mini_cric))
    application.add_handler(CommandHandler('minicric',         handle_mini_cric))
    application.add_handler(CommandHandler('mini_cric_cancel', handle_mini_cric_cancel))
    application.add_handler(CommandHandler('minicric_cancel',  handle_mini_cric_cancel))
    application.add_handler(CommandHandler('mini_cric_refresh', handle_mini_cric_refresh, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler('minicric_refresh',  handle_mini_cric_refresh, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler('refresh',          handle_mini_cric_refresh, filters=filters.ChatType.PRIVATE))
    application.add_handler(CommandHandler('end',              handle_mini_cric_end, filters=filters.ChatType.PRIVATE))


    # Admin
    application.add_handler(CommandHandler('add_player', wrap_admin_logging(add_player, "Add/Update Player (Cricket)")))
    application.add_handler(CommandHandler('map_api', map_api))
    application.add_handler(CommandHandler('removeplayer', wrap_admin_logging(remove_player, "Remove Player")))
    application.add_handler(CommandHandler('stats', get_player_stats))
    application.add_handler(CommandHandler('reset_matches', wrap_admin_logging(reset_matches, "Force Reset Match State")))
    from handlers.admin import check_role_stats
    application.add_handler(CommandHandler('check', check_role_stats))

    # Mod management
    from handlers.admin import add_mod_handler, remove_mod_handler
    application.add_handler(CommandHandler('mod', wrap_admin_logging(add_mod_handler, "Add Moderator")))
    application.add_handler(CommandHandler('unmod', wrap_admin_logging(remove_mod_handler, "Remove Moderator")))
    application.add_handler(CommandHandler('modrm', wrap_admin_logging(remove_mod_handler, "Remove Moderator")))
    from handlers.admin import list_mods_handler
    application.add_handler(CommandHandler('mods', list_mods_handler))

    # Stat modifiers
    from handlers.admin import (
        change_cap, change_wk, change_top, change_middle,
        change_defence, change_pacer, change_spinner,
        change_allrounder, change_finisher, change_fielder,
        set_stats, fix_roles_command, migrate_roles_command,
        add_role_command, rem_role_command, non_role_fix,
        run_fix_now_command, revert_command,
        add_player_ipl, add_role_ipl, rem_role_ipl, update_image_command,
        enable_ipl_command, disable_ipl_command,
        handle_remove_ipl, handle_clearcache, update_image_fifa,
        remove_player_fifa, player_list_ipl,
        add_role_test, rem_role_test, rem_player_odi, rem_player_test, add_player_test,
    )
    application.add_handler(CommandHandler('removeplayerfifa', wrap_admin_logging(remove_player_fifa, "Remove Player (FIFA)")))

    # WWE Admin commands
    from handlers.admin import add_player_wwe, remove_player_wwe, update_image_wwe
    application.add_handler(CommandHandler('add_playerwwe',    wrap_admin_logging(add_player_wwe, "Add Superstar (WWE)")))
    application.add_handler(CommandHandler('addplayerwwe',     wrap_admin_logging(add_player_wwe, "Add Superstar (WWE)")))
    application.add_handler(CommandHandler('remove_playerwwe', wrap_admin_logging(remove_player_wwe, "Remove Superstar (WWE)")))
    application.add_handler(CommandHandler('removeplayerwwe',  wrap_admin_logging(remove_player_wwe, "Remove Superstar (WWE)")))
    application.add_handler(CommandHandler('update_imagewwe',  wrap_admin_logging(update_image_wwe, "Update Superstar Image (WWE)")))

    application.add_handler(CommandHandler('changecap', wrap_admin_logging(change_cap, "Modify Captain Stat")))
    application.add_handler(CommandHandler('changewk', wrap_admin_logging(change_wk, "Modify WK Stat")))
    application.add_handler(CommandHandler('changetop', wrap_admin_logging(change_top, "Modify Top Order Stat")))
    application.add_handler(CommandHandler('changemiddle', wrap_admin_logging(change_middle, "Modify Middle Order Stat")))
    application.add_handler(CommandHandler('changedefence', wrap_admin_logging(change_defence, "Modify Defence Stat")))
    application.add_handler(CommandHandler('changepacer', wrap_admin_logging(change_pacer, "Modify Pacer Stat")))
    application.add_handler(CommandHandler('changespinner', wrap_admin_logging(change_spinner, "Modify Spinner Stat")))
    application.add_handler(CommandHandler('changeallrounder', wrap_admin_logging(change_allrounder, "Modify All Rounder Stat")))
    application.add_handler(CommandHandler('changefinisher', wrap_admin_logging(change_finisher, "Modify Finisher Stat")))
    application.add_handler(CommandHandler('changefielder', wrap_admin_logging(change_fielder, "Modify Fielder Stat")))
    application.add_handler(CommandHandler('setstats', wrap_admin_logging(set_stats, "Set Player Stats")))
    application.add_handler(CommandHandler('fix_roles', wrap_admin_logging(fix_roles_command, "Run Fix Roles")))
    application.add_handler(CommandHandler('migrate_roles', wrap_admin_logging(migrate_roles_command, "Run Migrate Roles")))
    application.add_handler(CommandHandler('add_role', wrap_admin_logging(add_role_command, "Add Player Role (Global)")))
    application.add_handler(CommandHandler('rem_role', wrap_admin_logging(rem_role_command, "Remove Player Role (Global)")))
    application.add_handler(CommandHandler('nonrolefix', wrap_admin_logging(non_role_fix, "Run Non-Role Fix")))
    application.add_handler(CommandHandler('run_fix_now', wrap_admin_logging(run_fix_now_command, "Force Database Alignment Fixes")))
    application.add_handler(CommandHandler('revert', wrap_admin_logging(revert_command, "Revert Database Operations")))
    application.add_handler(CommandHandler('add_playeripl', wrap_admin_logging(add_player_ipl, "Add Player (IPL)")))
    application.add_handler(CommandHandler('add_roleipl', wrap_admin_logging(add_role_ipl, "Add Player Role (IPL)")))
    application.add_handler(CommandHandler('rem_roleipl', wrap_admin_logging(rem_role_ipl, "Remove Player Role (IPL)")))
    application.add_handler(CommandHandler('removeipl', wrap_admin_logging(handle_remove_ipl, "Remove Player from IPL")))
    application.add_handler(CommandHandler('add_playertest', wrap_admin_logging(add_player_test, "Add Player (Test)")))
    application.add_handler(CommandHandler('add_roletest', wrap_admin_logging(add_role_test, "Add Player Role (Test)")))
    application.add_handler(CommandHandler('rem_roletest', wrap_admin_logging(rem_role_test, "Remove Player Role (Test)")))
    application.add_handler(CommandHandler('rem_playerodi', wrap_admin_logging(rem_player_odi, "Remove Player from ODI")))
    application.add_handler(CommandHandler('rem_playertest', wrap_admin_logging(rem_player_test, "Remove Player from Test")))
    application.add_handler(CommandHandler('update_image', wrap_admin_logging(update_image_command, "Update Player Image (Cricket)")))
    application.add_handler(CommandHandler('enable_ipl', wrap_admin_logging(enable_ipl_command, "Enable IPL Mode")))
    application.add_handler(CommandHandler('disable_ipl', wrap_admin_logging(disable_ipl_command, "Disable IPL Mode")))
    application.add_handler(CommandHandler('clearcache', wrap_admin_logging(handle_clearcache, "Flush Cache Databases")))
    application.add_handler(CommandHandler('update_imagefifa', wrap_admin_logging(update_image_fifa, "Update Player Image (FIFA)")))
    # FIFA commands
    from handlers.admin import add_player_fifa
    application.add_handler(CommandHandler('add_playerfifa', wrap_admin_logging(add_player_fifa, "Add Player (FIFA)")))
    application.add_handler(CommandHandler('addplayerfifa',  wrap_admin_logging(add_player_fifa, "Add Player (FIFA)")))
    application.add_handler(CommandHandler('addplayer',      wrap_admin_logging(add_player, "Add/Update Player (Cricket)")))

    from handlers.admin import handle_broadcast, handle_broadcast_callback, handle_banner
    application.add_handler(CommandHandler('broadcast', wrap_admin_logging(handle_broadcast, "Send Broadcast Message")))
    application.add_handler(CommandHandler('bc', wrap_admin_logging(handle_broadcast, "Send Broadcast Message")))
    application.add_handler(CallbackQueryHandler(handle_broadcast_callback, pattern=r"^bc_"))
    application.add_handler(CommandHandler('banner', wrap_admin_logging(handle_banner, "Modify Banner overrides")))

    # Card Catalog Admin commands
    from handlers.admin import handle_add_card, handle_update_card, handle_remove_card, handle_gift_coins, handle_gift_pack, handle_add_packall, handle_ban_command, handle_unban_command
    application.add_handler(CommandHandler('add_card',    wrap_admin_logging(handle_add_card,    "Add Card to Catalog")))
    application.add_handler(CommandHandler('update_card', wrap_admin_logging(handle_update_card, "Update Card OVR/Rarity")))
    application.add_handler(CommandHandler('remove_card', wrap_admin_logging(handle_remove_card, "Remove Card from Catalog & Inventories")))
    application.add_handler(CommandHandler('rem_card',    wrap_admin_logging(handle_remove_card, "Remove Card from Catalog & Inventories")))
    application.add_handler(CommandHandler('gift',        wrap_admin_logging(handle_gift_coins,  "Gift Card Coins")))
    application.add_handler(CommandHandler('gift_pack',   wrap_admin_logging(handle_gift_pack,   "Gift Pack to User")))
    application.add_handler(CommandHandler('add_packall', wrap_admin_logging(handle_add_packall, "Gift Pack to All Users")))
    application.add_handler(CommandHandler('bban',        wrap_admin_logging(handle_ban_command, "Ban User")))
    application.add_handler(CommandHandler('unbban',      wrap_admin_logging(handle_unban_command, "Unban User")))

    # ── PKL Admin Commands ────────────────────────────────────────────────────
    from handlers.admin import add_player_pkl, remove_player_pkl, update_image_pkl, handle_botstatus, handle_add_achievement, handle_rem_achievement
    application.add_handler(CommandHandler('add_playerpkl',    wrap_admin_logging(add_player_pkl,    "Add PKL Player")))
    application.add_handler(CommandHandler('rem_playerpkl',    wrap_admin_logging(remove_player_pkl, "Remove PKL Player")))
    application.add_handler(CommandHandler('update_imagepkl',  wrap_admin_logging(update_image_pkl,  "Update Player Image (PKL)")))
    application.add_handler(CommandHandler('updateimagepkl',   wrap_admin_logging(update_image_pkl,  "Update Player Image (PKL)")))
    application.add_handler(CommandHandler('botstatus',        handle_botstatus))
    application.add_handler(CommandHandler('add_achievement',  handle_add_achievement))
    application.add_handler(CommandHandler('rem_achievement',  handle_rem_achievement))




    # Game
    from handlers.challenge import challenge_unified, challenge_ipl, challenge_odi, challenge_test, challenge_fifa
    application.add_handler(CommandHandler('challenge_ipl', challenge_ipl))
    application.add_handler(CommandHandler('challenge_odi', challenge_odi))
    application.add_handler(CommandHandler('challenge_intl', challenge_odi)) # alias
    application.add_handler(CommandHandler('challenge_test', challenge_test))
    application.add_handler(CommandHandler('challenge_fifa', challenge_fifa))
    
    # Aliases for easier typing
    application.add_handler(CommandHandler('challengeipl', challenge_ipl))
    application.add_handler(CommandHandler('challengeodi', challenge_odi))
    application.add_handler(CommandHandler('challengeintl', challenge_odi)) # alias
    application.add_handler(CommandHandler('challengetest', challenge_test))
    application.add_handler(CommandHandler('challengefifa', challenge_fifa))
    
    application.add_handler(CommandHandler('challenge', challenge_unified))

    # WWE challenge commands
    application.add_handler(CommandHandler('challengewwe',   challenge_wwe))
    application.add_handler(CommandHandler('challenge_wwe',  challenge_wwe))

    # PKL challenge commands
    from handlers.challenge import challenge_pkl
    application.add_handler(CommandHandler('challenge_pkl',  challenge_pkl))
    application.add_handler(CommandHandler('challengepkl',   challenge_pkl))

    # User Profile
    from handlers.profile import handle_profile, cb_profile_achievements, cb_profile_back
    application.add_handler(CommandHandler('myprofile', handle_profile))
    application.add_handler(CallbackQueryHandler(cb_profile_achievements, pattern=r"^profile_ach\|"))
    application.add_handler(CallbackQueryHandler(cb_profile_back,         pattern=r"^profile_back\|"))

    # ── Card System ───────────────────────────────────────────────
    from handlers.cards import (
        handle_pack, handle_inventory, handle_mycards, handle_viewcard,
        handle_trade_card, handle_quest,
        handle_ggive, handle_multi_sell,
        cb_pack_sport, cb_pack_tier, cb_pack_confirm, cb_pack_back,
        cb_inv_packs, cb_inv_open,
        cb_mc_page, cb_mc_collections, cb_mc_sort,
        cb_vc_fmt, cb_vc_name, cb_vc_fav, cb_vc_unfav, cb_vc_sell, cb_vc_sell_ok,
        cb_tr_page, cb_tr_offer, cb_tr_pick, cb_tr_confirm, cb_tr_decline, cb_tr_cancel,
        cb_tr_tpage,
        cb_quest_claim,
        cb_msell_ok, cb_msell_cancel,
    )
    # Commands
    from handlers.cards import (
        handle_offer, handle_share, cb_offer_claim, cb_offer_confirm, cb_offer_cancel,
        cb_offer_insuf, cb_ref_refresh
    )
    from handlers.admin import (
        handle_create_edition, handle_drop_edition, handle_editionlist,
        handle_addplayercard, handle_takeplayercard, handle_add_offer,
        handle_remove_offer, add_role_fifa_command, rem_role_fifa_command
    )
    application.add_handler(CommandHandler('pack',       handle_pack))
    application.add_handler(CommandHandler('inventory',  handle_inventory))
    application.add_handler(CommandHandler('mycards',    handle_mycards))
    application.add_handler(CommandHandler('viewcard',   handle_viewcard))
    application.add_handler(CommandHandler('trade_card', handle_trade_card))
    application.add_handler(CommandHandler('quest',      handle_quest))
    application.add_handler(CommandHandler('ggive',      handle_ggive))
    application.add_handler(CommandHandler('multi_sell', handle_multi_sell))
    application.add_handler(CommandHandler('offer',      handle_offer))
    application.add_handler(CommandHandler('share',      handle_share))
    application.add_handler(CommandHandler('referrals',  handle_share))
    application.add_handler(CommandHandler('create',     wrap_admin_logging(handle_create_edition, "Create Special Edition")))
    application.add_handler(CommandHandler('drop',       wrap_admin_logging(handle_drop_edition, "Drop Special Edition")))
    application.add_handler(CommandHandler('editionlist', handle_editionlist))
    application.add_handler(CommandHandler('addplayercard', wrap_admin_logging(handle_addplayercard, "Add Player Edition Card")))
    application.add_handler(CommandHandler('takeplayercard', wrap_admin_logging(handle_takeplayercard, "Take Player Edition Card")))
    application.add_handler(CommandHandler('add_offer', wrap_admin_logging(handle_add_offer, "Add Special Edition Offer")))
    application.add_handler(CommandHandler('remove_offer', wrap_admin_logging(handle_remove_offer, "Remove Special Edition Offer")))
    application.add_handler(CommandHandler('add_rolefifa', wrap_admin_logging(add_role_fifa_command, "Add FIFA Role")))
    application.add_handler(CommandHandler('rem_rolefifa', wrap_admin_logging(rem_role_fifa_command, "Remove FIFA Role")))
    application.add_handler(CommandHandler('remove_rolefifa', wrap_admin_logging(rem_role_fifa_command, "Remove FIFA Role")))

    # Coin Flip Bet
    application.add_handler(CommandHandler('bbet', handle_bbet))


    # ── Check-In ─────────────────────────────────────────────────────────────
    from handlers.checkin import handle_checkin
    application.add_handler(CommandHandler('checkin', handle_checkin))

    # ── Sort & Collections ───────────────────────────────────────────────────
    from handlers.cards import handle_sort, handle_collections
    application.add_handler(CommandHandler('sort', handle_sort))
    # /collections removed as requested — accessible via /mycards Collections button

    # Standings / Leaderboard
    from handlers.standings import handle_standings, handle_standings_callback
    application.add_handler(CommandHandler('standings', handle_standings))
    application.add_handler(CallbackQueryHandler(handle_standings_callback, pattern=r"^lb_"))

    # Swap System
    from handlers.swap import (
        handle_swap_pick1, handle_swap_pick2, handle_swap_cancel
    )
    from handlers.draft import handle_terminate
    application.add_handler(CallbackQueryHandler(handle_terminate,   pattern=r"^terminate\|"))
    application.add_handler(CallbackQueryHandler(handle_swap_pick1,  pattern=r"^swap1\|"))
    application.add_handler(CallbackQueryHandler(handle_swap_pick2,  pattern=r"^swap2\|"))
    application.add_handler(CallbackQueryHandler(handle_swap_cancel, pattern=r"^swapcancel\|"))

    # Card system callbacks (specific patterns BEFORE the catch-all)
    application.add_handler(CallbackQueryHandler(cb_pack_sport,   pattern=r"^pack_sport\|"))
    application.add_handler(CallbackQueryHandler(cb_pack_tier,    pattern=r"^pack_tier\|"))
    application.add_handler(CallbackQueryHandler(cb_pack_confirm, pattern=r"^pack_confirm\|"))
    application.add_handler(CallbackQueryHandler(cb_pack_back,    pattern=r"^pack_back\|"))
    application.add_handler(CallbackQueryHandler(cb_inv_packs,    pattern=r"^inv_packs\|"))
    application.add_handler(CallbackQueryHandler(cb_inv_open,     pattern=r"^inv_open\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_page,      pattern=r"^mc_page\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_collections, pattern=r"^mc_collections\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_sort,      pattern=r"^mc_sort\|"))
    application.add_handler(CallbackQueryHandler(cb_vc_fmt,       pattern=r"^vc_fmt\|"))
    application.add_handler(CallbackQueryHandler(cb_vc_name,      pattern=r"^vc_name\|"))
    application.add_handler(CallbackQueryHandler(cb_vc_fav,       pattern=r"^vc_fav\|"))
    application.add_handler(CallbackQueryHandler(cb_vc_unfav,     pattern=r"^vc_unfav\|"))
    application.add_handler(CallbackQueryHandler(cb_vc_sell,      pattern=r"^vc_sell\|"))
    application.add_handler(CallbackQueryHandler(cb_vc_sell_ok,   pattern=r"^vc_sell_ok\|"))
    application.add_handler(CallbackQueryHandler(cb_tr_page,      pattern=r"^tr_page\|"))
    application.add_handler(CallbackQueryHandler(cb_tr_offer,     pattern=r"^tr_offer\|"))
    application.add_handler(CallbackQueryHandler(cb_tr_pick,      pattern=r"^tr_pick\|"))
    application.add_handler(CallbackQueryHandler(cb_tr_confirm,   pattern=r"^tr_confirm\|"))
    application.add_handler(CallbackQueryHandler(cb_tr_decline,   pattern=r"^tr_decline\|"))
    application.add_handler(CallbackQueryHandler(cb_tr_cancel,    pattern=r"^tr_cancel\|"))
    application.add_handler(CallbackQueryHandler(cb_tr_tpage,     pattern=r"^tr_tpage\|"))
    application.add_handler(CallbackQueryHandler(cb_quest_claim,  pattern=r"^quest_claim\|"))
    application.add_handler(CallbackQueryHandler(cb_msell_ok,     pattern=r"^msell_ok\|"))
    application.add_handler(CallbackQueryHandler(cb_msell_cancel, pattern=r"^msell_cancel\|"))
    application.add_handler(CallbackQueryHandler(cb_offer_claim,   pattern=r"^offer_claim\|"))
    application.add_handler(CallbackQueryHandler(cb_offer_confirm, pattern=r"^offer_confirm\|"))
    application.add_handler(CallbackQueryHandler(cb_offer_cancel,  pattern=r"^offer_cancel\|"))
    application.add_handler(CallbackQueryHandler(cb_offer_insuf,   pattern=r"^offer_insuf$"))
    application.add_handler(CallbackQueryHandler(cb_ref_refresh,   pattern=r"^ref_refresh\|"))

    # Mini-Cricket Commands & Callbacks
    from handlers.mini_cric import (
        cb_mc_accept, cb_mc_decline, cb_mc_cancel, cb_mc_toss, cb_mc_decision,
        cb_mc_bowl, cb_mc_shot
    )
    from handlers.admin import cb_admin_card, cb_admin_pick

    application.add_handler(CallbackQueryHandler(cb_mc_accept,   pattern=r"^mc_acc\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_decline,  pattern=r"^mc_dec\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_cancel,   pattern=r"^mc_can\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_toss,     pattern=r"^mc_toss\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_decision, pattern=r"^mc_decide\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_bowl,     pattern=r"^mc_bowl\|"))
    application.add_handler(CallbackQueryHandler(cb_mc_shot,     pattern=r"^mc_shot\|"))
    application.add_handler(CallbackQueryHandler(cb_admin_card,  pattern=r"^adm_card\|"))
    application.add_handler(CallbackQueryHandler(cb_admin_pick,  pattern=r"^adm_pick\|"))

    # Catch-all callback (must be LAST)
    application.add_handler(CallbackQueryHandler(handle_callback))

    # ---- HEALTH SERVER (FREE TIER FIX) ----
    import threading
    import os
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")

        def do_HEAD(self):
            # Heroku/Koyeb health check probes use HEAD — return 200 silently
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            pass  # Suppress HTTP request logs to keep console clean

    def start_health_server():
        port = int(os.environ.get("PORT", 8000))
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        server.serve_forever()

    threading.Thread(target=start_health_server, daemon=True).start()


    async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        err_str = str(err)
        # Auto-recover if webhook was set externally or during container overlap
        if "can't use getUpdates method while webhook is active" in err_str or "Conflict: terminated by setWebhook" in err_str:
            try:
                await context.bot.delete_webhook(drop_pending_updates=True)
                logging.getLogger(__name__).warning("Resolved Telegram Conflict: deleted active webhook and cleared pending updates.")
            except Exception as e:
                logging.getLogger(__name__).error(f"Failed to auto-delete webhook: {e}")
            return

        # Silently ignore known benign post-restart / network noise
        _IGNORE_ERRORS = (
            "Query is too old",
            "Message to be replied not found",
            "Message is not modified",
            "Task was destroyed but it is pending",
            "Connection closed",
            "ReadError",
            "NetworkError",
            "ConnectTimeout",
            "TimedOut",
            "ReadTimeout",
            "Bad Gateway",
            "502 Bad Gateway",
        )
        err_type = type(err).__name__
        if any(e.lower() in err_str.lower() for e in _IGNORE_ERRORS) or err_type in _IGNORE_ERRORS:
            logging.getLogger(__name__).warning(f"Transient network/update noise suppressed: {err_type}: {err}")
            return  # Drop cleanly — not a real bug
        logging.getLogger(__name__).error(msg="Exception while handling an update:", exc_info=err)


    # Trade System
    
    application.add_error_handler(error_handler)

    # Clear any lingering webhook directly via Telegram API before polling starts.
    # This prevents the 'Conflict: can't use getUpdates method while webhook is active' error
    # after container restarts or deployment overlaps.
    try:
        import urllib.request
        import json
        _wh_url = f"https://api.telegram.org/bot{BOT_TOKEN}/deleteWebhook?drop_pending_updates=true"
        with urllib.request.urlopen(_wh_url, timeout=10) as _resp:
            _wh_data = json.loads(_resp.read().decode())
            logging.getLogger(__name__).info(f"Startup deleteWebhook check: {_wh_data}")
    except Exception as _wh_err:
        logging.getLogger(__name__).warning(f"Startup deleteWebhook check skipped or failed: {_wh_err}")

    print("Bot is running (Polling mode, Free tier compatible)...")
    # drop_pending_updates=True: on restart, skip all queued updates that
    # accumulated while the bot was offline. This prevents:
    #   1. Ghost challenge banners (old /challenge commands replaying)
    #   2. Rate limit bursts (processing 30+ stale commands at startup)
    #   3. Stale button callbacks causing match state corruption
    # Active match data in MongoDB is safe — _startup_recovery restores the UI.
    application.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)
