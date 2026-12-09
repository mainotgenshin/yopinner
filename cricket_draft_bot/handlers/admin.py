# handlers/admin.py
import time
from telegram import Update
from telegram.ext import ContextTypes
import logging
from database import save_player, save_match
from utils.images import download_image
import uuid
import os
from utils.permissions import check_admin, check_owner, can_manage_bot
from database import add_mod, remove_mod
from telegram.helpers import escape_markdown

def esc(t):
    return escape_markdown(str(t), version=1)

logger = logging.getLogger(__name__)


async def _resolve_or_make_player_id(
    name: str,
    prefix: str,
    sport_filter: str | None = None,
) -> tuple[dict | None, str]:
    """
    Look up an existing player by exact case-insensitive name (scoped to `sport_filter`),
    or generate a guaranteed collision-free `player_id` with `prefix` (capped safely for
    Telegram 64-byte callback_data limits).
    Returns (existing_player_doc_or_None, player_id).
    """
    import re as _re
    from database import get_db, get_player

    db = get_db()
    exact_rx = _re.compile(f"^{_re.escape(name.strip())}$", _re.IGNORECASE)
    query: dict = {"name": exact_rx}
    if sport_filter:
        sf = sport_filter.lower()
        if sf == "cricket":
            query["$or"] = [{"sport": "cricket"}, {"sport": {"$exists": False}}, {"sport": None}]
        elif sf in ("football", "fifa"):
            query["sport"] = {"$in": ["football", "fifa"]}
        elif sf in ("kabaddi", "pkl"):
            query["sport"] = {"$in": ["kabaddi", "pkl"]}
        else:
            query["sport"] = sf

    existing = await db.players.find_one(query)
    if existing:
        existing.pop("_id", None)
        return existing, existing["player_id"]

    slug = _re.sub(r"[^A-Z0-9]+", "_", name.strip().upper()).strip("_") or "PLAYER"
    base_pid = f"{prefix}{slug[:24]}"
    candidate = base_pid
    suffix = 2
    while await get_player(candidate):
        sfx = f"_{suffix}"
        candidate = f"{prefix}{slug[:max(1, 24 - len(sfx))]}{sfx}"
        suffix += 1
    return None, candidate

# ── Pending admin disambiguation picks (for /setstats & /update_image*) ──────
_PENDING_ADMIN_PICKS: dict = {}
_PENDING_PICK_TTL = 600.0  # 10 minutes
_ADMIN_SPORT_LABELS = {
    'cricket':  ('🏏', 'Cricket'),
    'kabaddi':  ('🤸', 'PKL'),
    'pkl':      ('🤸', 'PKL'),
    'football': ('⚽', 'FIFA'),
    'fifa':     ('⚽', 'FIFA'),
    'wwe':      ('🤼', 'WWE'),
}


def _store_pending_pick(payload: dict) -> str:
    """Stores a pending admin player-selection payload and returns an 8-char token."""
    now = time.time()
    if len(_PENDING_ADMIN_PICKS) > 200:
        stale = [k for k, v in _PENDING_ADMIN_PICKS.items() if now - v.get("created_at", 0) > _PENDING_PICK_TTL]
        for k in stale:
            _PENDING_ADMIN_PICKS.pop(k, None)
    token = uuid.uuid4().hex[:8]
    payload["created_at"] = now
    _PENDING_ADMIN_PICKS[token] = payload
    return token


async def _resolve_player_or_prompt(
    message,
    admin_id: int,
    name: str,
    sport_filter: str | None,
    pending_payload: dict,
    action_label: str,
    not_found_msg: str | None = None,
):
    """
    Search for `name` (optionally scoped by `sport_filter`).
    Returns the matched player dict if unambiguous (1 result or 1 exact name match).
    Otherwise sends an inline-button disambiguation prompt and returns None.
    """
    import html as _html
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from database import search_players_by_name

    results = await search_players_by_name(name, sport_filter, limit=25)
    if not results:
        if not_found_msg:
            await message.reply_text(not_found_msg)
        else:
            hint = f" (sport={sport_filter})" if sport_filter else ""
            await message.reply_text(f"❌ Player '{name}'{hint} not found.")
        return None

    if len(results) == 1:
        return results[0]

    exact = [r for r in results if str(r.get("name") or "").lower() == name.lower()]
    if len(exact) == 1:
        return exact[0]

    target_all = exact if len(exact) > 1 else results
    display = target_all[:8]
    pending_payload["admin_id"] = admin_id
    pending_payload["candidates"] = [r["player_id"] for r in display]
    token = _store_pending_pick(pending_payload)

    buttons = []
    for idx, r in enumerate(display):
        sp = (r.get("sport") or "cricket").lower()
        s_icon, s_name = _ADMIN_SPORT_LABELS.get(sp, ('🏏', 'Cricket'))
        buttons.append([
            InlineKeyboardButton(
                f"{s_icon} {r['name']} ({s_name})",
                callback_data=f"adm_pick|{token}|{idx}",
            )
        ])
    buttons.append([InlineKeyboardButton("❌ Cancel", callback_data=f"adm_pick|{token}|x")])

    header = (
        f"🔍 <b>Multiple players found matching</b> <code>{_html.escape(name)}</code>:\n\n"
        f"Tap a player below to {action_label}:"
    )
    if len(target_all) > 8:
        header += f"\n<i>(Showing first 8 of {len(target_all)} matches)</i>"

    await message.reply_text(header, reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
    return None


async def _apply_set_stats(p: dict, kwargs: dict) -> tuple[bool, str, bool]:
    """
    Apply stat kwargs to player `p` and persist to DB.
    Returns (success, response_text, use_markdown).
    """
    from database import save_player

    sport = p.get('sport', 'cricket')
    stats = p.get('stats', {})
    changes = []

    if sport == 'wwe':
        wwe_key_map = {
            'power': 'power', 'speed': 'speed',
            'technique': 'technique', 'tech': 'technique',
            'stamina': 'stamina', 'stam': 'stamina',
            'durability': 'durability', 'dur': 'durability',
            'charisma': 'charisma', 'char': 'charisma',
            'aggression': 'aggression', 'agg': 'aggression',
            'intelligence': 'intelligence', 'intel': 'intelligence',
            'aerial': 'aerial',
            'submission': 'submission', 'sub': 'submission',
        }
        wwe_stats = stats.get('wwe', {})
        has_updates = False
        for k, v in kwargs.items():
            if k == 'format': continue
            sk = wwe_key_map.get(k)
            if not sk: continue
            try:
                val = max(1, min(100, int(v)))
                old = wwe_stats.get(sk, 'N/A')
                wwe_stats[sk] = val
                changes.append(f"WWE {sk}: {old} → {val}")
                has_updates = True
            except ValueError:
                return False, f"❌ Invalid value for {k}: `{v}` (must be 1-100)", True
        if not has_updates:
            return (
                False,
                "⚠️ No valid WWE stats found.\nKeys: power, speed, tech, stamina, dur, char, agg, intel, aerial, sub",
                True,
            )
        stats['wwe'] = wwe_stats

    elif sport in ('football', 'fifa'):
        fifa_key_map = {
            'st': 'ST', 'cf': 'CF', 'gk': 'GK',
            'lw': 'LW', 'rw': 'RW', 'cam': 'CAM',
            'cm': 'CM', 'cdm': 'CDM', 'cb': 'CB',
            'lb': 'LB', 'rb': 'RB',
        }
        fifa_stats = stats.get('fifa', {})
        has_updates = False
        for k, v in kwargs.items():
            if k in ('format', 'sport'): continue
            if k in ('overall', 'ovr'):
                try:
                    val = max(1, min(100, int(v)))
                    old = p.get('overall', 'N/A')
                    p['overall'] = val
                    changes.append(f"FIFA Overall: {old} → {val}")
                    has_updates = True
                except ValueError:
                    return False, f"❌ Invalid value for {k}: `{v}` (must be 1-100)", True
                continue
            sk = fifa_key_map.get(k)
            if not sk: continue
            try:
                val = max(1, min(100, int(v)))
                old = fifa_stats.get(sk, 'N/A')
                fifa_stats[sk] = val
                changes.append(f"FIFA {sk}: {old} → {val}")
                has_updates = True
            except ValueError:
                return False, f"❌ Invalid value for {k}: `{v}` (must be 1-100)", True
        if not has_updates:
            return (
                False,
                "⚠️ No valid FIFA stats found.\nKeys: overall, st, cf, gk, lw, rw, cam, cm, cdm, cb, lb, rb",
                True,
            )
        stats['fifa'] = fifa_stats

    elif sport in ('kabaddi', 'pkl'):
        pkl_key_map = {
            'cap': 'captain', 'captain': 'captain',
            'raider': 'raider', 'raid': 'raider',
            'ldef': 'left_defender', 'left_defender': 'left_defender', 'leftdefender': 'left_defender',
            'rdef': 'right_defender', 'right_defender': 'right_defender', 'rightdefender': 'right_defender',
            'ar': 'all_rounder', 'all_rounder': 'all_rounder', 'allrounder': 'all_rounder',
        }
        pkl_label_map = {
            'captain': 'Captain',
            'raider': 'Raider',
            'left_defender': 'Left Defender',
            'right_defender': 'Right Defender',
            'all_rounder': 'All Rounder',
        }
        pkl_stats = stats.get('pkl', {})
        has_updates = False
        for k, v in kwargs.items():
            if k in ('format', 'sport'): continue
            sk = pkl_key_map.get(k)
            if not sk: continue
            try:
                val = max(1, min(100, int(v)))
                old = pkl_stats.get(sk, 'N/A')
                pkl_stats[sk] = val
                clean_lbl = pkl_label_map.get(sk, sk.replace('_', ' ').title())
                changes.append(f"PKL {clean_lbl}: {old} → {val}")
                has_updates = True
            except ValueError:
                return False, f"❌ Invalid value for {k}: `{v}` (must be 1-100)", True
        if not has_updates:
            return False, "⚠️ No valid PKL stats found.\nKeys: cap, raider, ldef, rdef, ar", True
        stats['pkl'] = pkl_stats

    else:
        cricket_key_map = {
            'cap': 'leadership', 'wk': 'wicket_keeping',
            'top': 'batting_power', 'mid': 'batting_control', 'def': 'batting_defence',
            'pacer': 'bowling_pace', 'pace': 'bowling_pace',
            'spinner': 'bowling_spin', 'spin': 'bowling_spin',
            'all': 'all_round', 'allrounder': 'all_round',
            'fin': 'finishing', 'field': 'fielding',
        }
        target_format = kwargs.get('format', 'all').lower()
        if target_format not in ['ipl', 'odi', 'test', 'all']:
            return False, "❌ format must be `ipl`, `odi`, `test`, or `all`.", True
        modes = ['ipl', 'odi', 'test'] if target_format == 'all' else [target_format]
        has_updates = False
        for k, v in kwargs.items():
            if k in ('format', 'sport'): continue
            sk = cricket_key_map.get(k)
            if not sk: continue
            try:
                val = max(1, min(100, int(v)))
                for mode in modes:
                    if mode == 'test' and sk == 'finishing':
                        continue
                    if mode not in stats: stats[mode] = {}
                    if mode == 'test':
                        p.setdefault('test_roles', [])
                    elif mode == 'ipl':
                        p.setdefault('ipl_roles', [])
                    old = stats[mode].get(sk, 'N/A')
                    stats[mode][sk] = val
                    changes.append(f"{mode.upper()} {k}: {old} → {val}")
                    has_updates = True
            except ValueError:
                return False, f"❌ Invalid value for {k}: `{v}` (must be 1-100)", True
        if not has_updates:
            if target_format == 'test' and any(k == 'fin' for k in kwargs):
                return False, "ℹ️ Test format does not use `fin` (Finisher) stats.", True
            return (
                False,
                "⚠️ No valid stats found.\nKeys: cap, wk, top, mid, def, all, pacer, spin, fin, field",
                True,
            )

    p['stats'] = stats
    await save_player(p)
    summary = "\n".join(esc(c) for c in changes)
    return True, f"✅ *Updated {esc(p['name'])}*\n\n{summary}", True


async def _apply_image_update(
    bot,
    chat_id: int,
    p: dict,
    target_format: str,
    url: str | None = None,
    photo_fid: str | None = None,
) -> tuple[bool, str, bool]:
    """
    Upload/resolve image (only after target player is confirmed) and save to DB.
    Returns (success, response_text, use_markdown).
    """
    from database import save_player, clear_player_cache, _invalidate_card_pool_cache

    if not photo_fid and url:
        try:
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=url,
                caption=f"Updated {target_format.upper()} image for {p['name']}",
            )
            photo_fid = sent.photo[-1].file_id
        except Exception as e:
            return False, f"❌ Failed to load image: {e}", False

    if not photo_fid and not url:
        return False, "❌ No photo found. Attach a photo or provide URL.", False

    if target_format == "ipl":
        if photo_fid:
            p["ipl_image_file_id"] = photo_fid
        if url:
            p["ipl_image_url"] = url
            p["image_url"] = url
    elif target_format == "test":
        if photo_fid and not url:
            p["image_file_id"] = photo_fid
        if url:
            p["test_image_url"] = url
            p["image_url"] = url
    elif target_format == "fifa":
        if photo_fid:
            p["image_file_id"] = photo_fid
        if url:
            p["fifa_image_url"] = url
            p["image_url"] = url
    elif target_format == "wwe":
        if photo_fid:
            p["image_file_id"] = photo_fid
        if url:
            p["wwe_image_url"] = url
            p["image_url"] = url
    elif target_format == "pkl":
        if "cards" not in p or not isinstance(p["cards"], dict):
            p["cards"] = {}
        if "pkl" not in p["cards"] or not isinstance(p["cards"]["pkl"], dict):
            p["cards"]["pkl"] = {}
        if photo_fid:
            p["image_file_id"] = photo_fid
        if url:
            p["cards"]["pkl"]["image"] = url
            p["pkl_image_url"] = url
            p["image_url"] = url
        elif photo_fid:
            p["cards"]["pkl"]["image"] = photo_fid
    else:  # odi (default cricket)
        if photo_fid:
            p["image_file_id"] = photo_fid
            p["odi_image_file_id"] = photo_fid
        if url:
            p["odi_image_url"] = url
            p["image_url"] = url

    await save_player(p)
    clear_player_cache()
    _invalidate_card_pool_cache()
    return True, f"✅ {target_format.upper()} image & Web URL updated for *{esc(p['name'])}*.", True


async def cb_admin_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles inline player disambiguation clicks from /setstats and /update_image*."""
    query = update.callback_query
    if not query:
        return
    if not await can_manage_bot(query.from_user.id):
        from utils.rate_limit import safe_answer_unauthorized
        await safe_answer_unauthorized(query, "⛔ This action is restricted to Bot Admins.")
        return

    parts = (query.data or "").split("|", 2)
    if len(parts) != 3:
        await query.answer("❌ Invalid selection.", show_alert=True)
        return
    _, token, choice = parts

    pending = _PENDING_ADMIN_PICKS.get(token)
    if not pending or (time.time() - pending.get("created_at", 0) > _PENDING_PICK_TTL):
        _PENDING_ADMIN_PICKS.pop(token, None)
        await query.answer("⌛ Selection expired. Please run the command again.", show_alert=True)
        try:
            await query.edit_message_text("⌛ Selection expired. Please run the command again.")
        except Exception:
            pass
        return

    if query.from_user.id != pending.get("admin_id"):
        from utils.rate_limit import safe_answer_unauthorized
        await safe_answer_unauthorized(query, "⛔ Only the admin who ran this command can choose.")
        return

    _PENDING_ADMIN_PICKS.pop(token, None)

    if choice == "x":
        await query.answer("Cancelled.")
        try:
            await query.edit_message_text("❌ Cancelled.")
        except Exception:
            pass
        return

    try:
        idx = int(choice)
        player_id = pending["candidates"][idx]
    except (ValueError, IndexError):
        await query.answer("❌ Invalid player choice.", show_alert=True)
        return

    from database import get_player
    p = await get_player(player_id)
    if not p:
        await query.answer("❌ Player not found.", show_alert=True)
        try:
            await query.edit_message_text("❌ Player not found in database.")
        except Exception:
            pass
        return

    await query.answer("Updating...")
    action_type = pending.get("type")
    if action_type == "setstats":
        _, resp_text, use_md = await _apply_set_stats(p, pending["kwargs"])
    elif action_type == "update_image":
        _, resp_text, use_md = await _apply_image_update(
            context.bot,
            update.effective_chat.id,
            p,
            pending["format"],
            url=pending.get("url"),
            photo_fid=pending.get("photo_fid"),
        )
    else:
        resp_text, use_md = "❌ Unknown pending action.", False

    try:
        await query.edit_message_text(resp_text, parse_mode="Markdown" if use_md else None)
    except Exception:
        try:
            await query.edit_message_text(resp_text)
        except Exception:
            pass

async def add_player(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /add_player name=Rohit Sharma roles=Captain,Hitting image=http...
    """
    if not await check_admin(update): return

    user_id = update.effective_user.id
    # Add admin check here if needed, for now assume anyone can add (or restricted by owner id in main?)
    # ideally config.admin_ids
    
    text = update.message.text.replace('/add_player', '').strip()
    if not text:
        await update.message.reply_text("Usage:\n/add_player name=X roles=A,B image=URL")
        return

    try:
        import re
        
        # Regex to capture key=value pairs, handling spaces and multi-word values
        # Looks for keywords (name, roles, image) followed by '=', then captures content until next keyword or end
        pattern = r'(name|roles|image)\s*=\s*(.*?)(?=\s+(?:name|roles|image)\s*=|$) '[:-1]
        
        # Implicit Name Handling:
        # If the text doesn't start with a keyword (name=, roles=, etc), assume the first part is the name
        raw_text = update.message.text.replace('/add_player', '').strip()
        
        if not re.match(r'^(name|roles|image)\s*=', raw_text, re.IGNORECASE):
            # User likely typed: "/add_player Virat Kohli roles=..."
            # We treat everything before the first keyword as the name
            # But simpler hack: just prepend "name=" and let the regex handle it
            raw_text = "name=" + raw_text

        # Add trailing space for regex lookahead
        raw_text += ' '
        
        matches = re.finditer(pattern, raw_text, re.IGNORECASE | re.DOTALL)
        parsed = {m.group(1).lower(): m.group(2).strip() for m in matches}
        
        if 'name' not in parsed or 'roles' not in parsed or 'image' not in parsed:
                raise ValueError("Missing required fields (name, roles, image)")
            
        name = parsed['name'].strip()
        # Handle comma-separated roles, stripping whitespace
        roles = [r.strip() for r in parsed['roles'].split(',') if r.strip()]
        
        # Validation: Check against ALLOWED POSITIONS
        from config import POSITIONS_T20
        # Normalize for comparison
        # Actually config.POSITIONS_T20 has titles "All-Rounder", "Captain" etc.
        # User input might vary slightly but we want strict.
        
        valid_roles = set(POSITIONS_T20)
        # Create a lowercase map for friendly suggestions
        valid_map = {r.lower(): r for r in valid_roles}
        # Add friendly aliases
        valid_map['all-rounder'] = "All Rounder" # legacy
        valid_map['all'] = "All Rounder"
        valid_map['all rounder'] = "All Rounder"
        valid_map['batting'] = "Top" # assumption? Or strict? 
        # Let's keep it strict but handle the "All Rounder" nuance.
        
        validated_roles = []
        for r in roles:
            clean_r = r.strip().lower()
            if clean_r in valid_map:
                validated_roles.append(valid_map[clean_r])
            else:
                 # Suggest valid roles
                 allowed_str = ", ".join(sorted(list(valid_roles)))
                 await update.message.reply_text(
                     f"❌ **Invalid Role:** `{r}`\n"
                     f"Allowed: {allowed_str}\n" 
                     f"**New Roles:** Top, Middle, All Rounder, Pacer, Spinner, Finisher, Fielder, Defence, Captain, WK",
                     parse_mode="Markdown"
                 )
                 return

        roles = validated_roles
        image_url = parsed['image'].strip()
            
        # ID Generation (exact-name lookup + collision-free slug)
        existing_p, player_id = await _resolve_or_make_player_id(name, "PL_", "cricket")

        # Handle Image
        msg = await context.bot.send_photo(chat_id=update.effective_chat.id, photo=image_url, caption=f"Added {name}")
        image_file_id = msg.photo[-1].file_id

        if existing_p:
            player = existing_p
            player["roles"] = roles
            player["image_url"] = image_url
            player["image_file_id"] = image_file_id
            player.setdefault("ipl_image_url", image_url)
            player.setdefault("ipl_image_file_id", image_file_id)
            player.setdefault("ipl_roles", list(roles))
        else:
            player = {
                "player_id": player_id,
                "name": name,
                "sport": "cricket",
                "roles": roles,
                "image_url": image_url,          # original web URL (for href preview)
                "image_file_id": image_file_id,  # Telegram file_id (backup / fallback)
                "ipl_image_url": image_url,      # same image used for IPL by default
                "ipl_image_file_id": image_file_id,
                "ipl_roles": list(roles),
                "api_reference": {},
                "stats": {}
            }
        await save_player(player)

        await update.message.reply_text(
            f"✅ Player Added!\nID: {player_id}\nName: {name}\nRoles: {roles}"
        )
        
    except Exception as e:
        await update.message.reply_text(
            f"❌ Error: {e}\n\n"
            "**Correct Syntax:**\n"
            "`/add_player name=Name roles=Role1,Role2 image=URL`"
        , parse_mode="Markdown")



async def add_player_fifa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /add_playerfifa name=Mbappe sport=football overall=91 pac=97 ...
    """
    if not await check_admin(update): return

    text = update.message.text.replace('/add_playerfifa', '').strip()
    
    # Help Text if empty or missing "="
    if not text or "=" not in text:
        await update.message.reply_text(
            "⚠️ **FIFA Player Usage:**\n\n"
            "**Outfielder:**\n"
            "`/add_playerfifa name=Mbappe sport=football overall=91 pac=97 sho=90 pas=80 dri=92 def=36 phy=78 positions=ST,LW image=URL`\n\n"
            "**Goalkeeper:**\n"
            "`/add_playerfifa name=Yashin overall=94 div=95 han=90 kic=85 ref=96 spd=60 pos=93 positions=GK image=URL`\n"
            "*(You can also mix outfield stats like pac, sho if relevant)*",
            parse_mode="Markdown"
        )
        return

    try:
        import re
        
        # Regex to capture key=value pairs
        # Added 'positions' to the list of keys
        keys = "name|sport|overall|pac|sho|pas|dri|def|phy|div|han|kic|ref|spd|pos|image|positions"
        # Use raw string r'' to avoid SyntaxWarning with \s
        pattern = rf'({keys})\s*=\s*(.*?)(?=\s+(?:{keys})\s*=|$) '[:-1]
        
        raw_text = text + ' '
        matches = re.finditer(pattern, raw_text, re.IGNORECASE | re.DOTALL)
        parsed = {m.group(1).lower(): m.group(2).strip() for m in matches}
        
        # Defaults
        parsed['sport'] = parsed.get('sport', 'football')
        
        # Required Validation
        required = ['name', 'overall', 'image']
        # Relax requirement for pac/sho etc if GK stats provided?
        # Let's say if positions=GK, we might look for div/han/etc.
        # But simpler: check if ANY stats provided.
        # Original: required = ['name', 'overall', 'image', 'pac', 'sho', 'pas', 'dri', 'def', 'phy']
        # The user might provide GK stats INSTEAD of outfield stats.
        
        is_gk_stats = any(k in parsed for k in ['div', 'han', 'kic', 'ref', 'spd', 'pos'])
        
        if not is_gk_stats:
             # Standard outfield check
             missing = [k for k in ['pac', 'sho', 'pas', 'dri', 'def', 'phy'] if k not in parsed]
             if missing:
                  await update.message.reply_text(f"❌ Missing outfield stats: {', '.join(missing)}")
                  return
        
        missing_basic = [k for k in required if k not in parsed]
        if missing_basic:
             await update.message.reply_text(f"❌ Missing basic fields: {', '.join(missing_basic)}")
             return

        # Parsing Values
        name = parsed['name']
        overall = int(parsed['overall'])
        pac = int(parsed.get('pac', 0))
        sho = int(parsed.get('sho', 0))
        pas = int(parsed.get('pas', 0))
        dri = int(parsed.get('dri', 0))
        df = int(parsed.get('def', 0))
        phy = int(parsed.get('phy', 0))
        
        # GK Stats
        div = int(parsed.get('div', 0))
        han = int(parsed.get('han', 0))
        kic = int(parsed.get('kic', 0))
        ref = int(parsed.get('ref', 0))
        spd_gk = int(parsed.get('spd', 0))
        pos_gk = int(parsed.get('pos', 0))
        
        image_url = parsed['image']
        
        # Calculate Positions (Logic from import_fifa_26.py)
        # ST, CF: (PAC + SHO + DRI) / 3
        st_rating = int((pac + sho + dri) / 3)
        cf_rating = st_rating
        
        # LW, RW: (PAC + DRI + PAS) / 3
        wing_rating = int((pac + dri + pas) / 3)
        
        # CAM: (PAS + DRI + SHO) / 3
        cam_rating = int((pas + dri + sho) / 3)
        
        # CM: (PAS + DRI + PHY) / 3
        cm_rating = int((pas + dri + phy) / 3)
        
        # CDM: (PAS + DEF + PHY) / 3 (Approx logic)
        cdm_rating = int((pas + df + phy) / 3)
        
        # LB, RB: (PAC + DEF + PAS) / 3
        fullback_rating = int((pac + df + pas) / 3)
        
        # CB: (DEF + PHY) / 2
        cb_rating = int((df + phy) / 2)
        
        if is_gk_stats:
            # Calculate Average of PROVIDED stats
            provided_gk_stats = [v for v in [div, han, kic, ref, spd_gk, pos_gk] if v > 0]
            if provided_gk_stats:
                 gk_avg = int(sum(provided_gk_stats) / len(provided_gk_stats))
                 # Fill zeros with average? Or just use average as rating?
                 # If user misses 'pos', it's better to ignore it than avg in a 0.
                 gk_rating = gk_avg
            else:
                 gk_rating = overall
        else:
            # Fallback for outfielders or missing GK stats
            gk_rating = 0
            
        # If user explicitly said Position=GK, force GK rating to be at least Overall
        # This fixes the issue where missing stats drag down the rating
        if 'positions' in parsed and 'GK' in parsed['positions'].upper():
             if gk_rating < (overall - 5): 
                 gk_rating = overall
        
        fifa_stats = {
            "ST": st_rating, "CF": cf_rating,
            "LW": wing_rating, "RW": wing_rating,
            "CAM": cam_rating, 
            "CM": cm_rating,
            "CDM": cdm_rating,
            "LB": fullback_rating, "RB": fullback_rating,
            "CB": cb_rating,
            "GK": gk_rating,
            "PAC": pac, "SHO": sho, "PAS": pas, "DRI": dri, "DEF": df, "PHY": phy,
            "DIV": div, "HAN": han, "KIC": kic, "REF": ref, "SPD": spd_gk, "POS": pos_gk
        }
        
        # Helper to deduce best positions (Top 3)
        # Check if user provided explicit positions
        if 'positions' in parsed:
            raw_pos = parsed['positions'].upper().split(',')
            best_positions = [p.strip() for p in raw_pos if p.strip()]
        else:
            # Auto-calculate
            pos_map = {k: v for k, v in fifa_stats.items() if k in ["ST", "CF", "LW", "RW", "CAM", "CM", "CDM", "LB", "RB", "CB"]}
            sorted_pos = sorted(pos_map.items(), key=lambda item: item[1], reverse=True)
            best_positions = [x[0] for x in sorted_pos[:3]]

        # Zero out non-best positions for clean consistency
        allowed_pos = set(best_positions)
        for bp in best_positions:
            if bp in {"LM", "RM", "LWB", "RWB"}:
                mapped = {"LM": "LW", "RM": "RW", "LWB": "LB", "RWB": "RB"}[bp]
                allowed_pos.add(mapped)
        for pos_key in ["ST", "CF", "LW", "RW", "CAM", "CM", "CDM", "LB", "RB", "CB", "GK"]:
            if pos_key not in allowed_pos:
                fifa_stats[pos_key] = 0
        
        
        # ID Generation (exact-name lookup + collision-free slug)
        _, player_id = await _resolve_or_make_player_id(name, "fifa_man_", "football")
        
        # Image Store
        msg = await context.bot.send_photo(chat_id=update.effective_chat.id, photo=image_url, caption=f"Added {name}")
        image_file_id = msg.photo[-1].file_id
        
        player_doc = {
            "player_id": player_id,
            "name": name,
            "sport": "football",
            "role": "Footballer",
            "roles": ["Footballer"],
            "positions": best_positions,
            "overall": overall,
            "stats": {
                "fifa": fifa_stats
            },
            "image_file_id": image_file_id,
            "fifa_image_url": image_url,
            "source_db": "manual"
        }
        
        await save_player(player_doc)
        
        await update.message.reply_text(
            f"✅ **FIFA Player Added!**\n"
            f"Name: {name} (OVR: {overall})\n"
            f"Best Pos: {', '.join(best_positions)}\n"
            f"Stats: ST:{st_rating} CM:{cm_rating} CB:{cb_rating}",
            parse_mode="Markdown"
        )

    except Exception as e:
        logger.error(f"Add FIFA Error: {e}")
        await update.message.reply_text(f"❌ Error: {e}")

async def generate_player_stats(player_id: str, update: Update, context: ContextTypes.DEFAULT_TYPE, is_callback=False, mode='odi'):
    """
    Shared logic to generate stats.
    mode: 'odi' or 'ipl' or 'test'
    """
    from database import get_player, save_player
    p = await get_player(player_id)
    
    if not p:
        msg = f"Player not found ({player_id})"
        if is_callback:
            try: await update.callback_query.answer(msg, show_alert=True)
            except: pass
        else:
            await update.message.reply_text(msg)
        return

    # Notify user
    mode_label = "IPL" if mode == 'ipl' else ("Test" if mode == 'test' else "ODI")
    if is_callback:
        await update.callback_query.answer(f"🔄 Generating {mode_label} stats...", show_alert=False)
        await update.callback_query.message.reply_text(f"🔄 Fetching {mode_label} stats for {p['name']}... Please wait.")
    else:
        await update.message.reply_text(f"🔄 Fetching {mode_label} stats for {p['name']}... Please wait.")
    
    from utils.scraper import scrape_player_stats
    
    # Determine roles for scraping context
    roles_to_use = p.get('ipl_roles', []) if mode == 'ipl' else p.get('roles', [])
    if not roles_to_use: roles_to_use = p.get('roles', []) # Fallback
    
    # Use Seeded/Scraped Stats
    ai_stats = await scrape_player_stats(p['name'], roles_to_use)
    
    # Update Specific Mode Stats
    current_stats = p.get('stats', {})
    
    if mode == 'ipl':
        current_stats['ipl'] = ai_stats['ipl']
        # source label maybe separate?
        if 'api_reference' not in p: p['api_reference'] = {}
        p['api_reference']['ipl_provider'] = ai_stats.get('source_label', 'Seeded')
    else:
        current_stats['odi'] = ai_stats.get('odi', ai_stats.get('international', {}))
        if 'api_reference' not in p: p['api_reference'] = {}
        p['api_reference']['provider'] = ai_stats.get('source_label', 'Seeded')
        
    p['stats'] = current_stats
    await save_player(p)
         
    # Nicer output
    stat_data = current_stats.get(mode, {})
    
    summary = (
        f"✅ **{mode_label} Stats Generated for {p['name']}**\n"
        f"Source: {ai_stats.get('source_label', 'Unknown')}\n\n"
        f"Use /stats {p['name']} to see full details."
    )
    
    if is_callback:
         await update.callback_query.message.reply_text(summary, parse_mode="Markdown")
    else:
         await update.message.reply_text(summary, parse_mode="Markdown")
    


async def map_api(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /map_api player_id=IND_ROHIT
    """
    text = update.message.text.replace('/map_api', '').strip()
    if not text:
        await update.message.reply_text("**Usage:**\n`/map_api player_id=ID`", parse_mode="Markdown")
        return

    if not await check_admin(update): return

    player_id = text.split('=')[1].strip() if '=' in text else text.strip()

    await generate_player_stats(player_id, update, context, is_callback=False, mode='odi')

async def handle_gen_odi_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    player_id = query.data.split('_', 2)[2] # gen_odi_ID
    if not await can_manage_bot(update.effective_user.id):
        await query.answer("⛔ Admin Only", show_alert=True)
        return
    await generate_player_stats(player_id, update, context, is_callback=True, mode='odi')

async def handle_gen_ipl_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    player_id = query.data.split('_', 2)[2] # gen_ipl_ID
    if not await can_manage_bot(update.effective_user.id):
        await query.answer("⛔ Admin Only", show_alert=True)
        return
    await generate_player_stats(player_id, update, context, is_callback=True, mode='ipl')

# Deprecated map_stats callback for backward compatibility or alias to intl?
async def handle_map_stats_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Map old map_ calls to intl
    query = update.callback_query
    try:
        player_id = query.data.split('_', 1)[1] 
    except:
        player_id = "UNKNOWN"
        
    await generate_player_stats(player_id, update, context, is_callback=True, mode='odi')

# Update add_player to include button
# This requires editing the add_player success block, which is lines 79-80.
# I will do that in a separate replacement call or include it here if ranges overlap.
# They don't overlap easily with this block replacing line 88+.
# Use MultiReplace? No, limited lines.
# I will implement generate_player_stats and update map_api first.


async def handle_remove_ipl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /removeipl Virat Kohli
    Removes IPL stats/data for the specified player.
    """
    if not await check_admin(update): return
    
    name = " ".join(context.args).strip()
    if not name:
        await update.message.reply_text("Usage: /removeipl Player Name")
        return
        
    from database import get_player_by_name, save_player
    
    player = await get_player_by_name(name)
    if not player:
        await update.message.reply_text(f"Player not found: {name}")
        return
        
    # Check if they even have IPL stats
    cleaned = False
    
    if 'stats' in player and 'ipl' in player['stats']:
        del player['stats']['ipl']
        cleaned = True
        
    # Remove top-level IPL fields if they exist
    for field in ['ipl_team', 'ipl_roles', 'ipl_image_file_id']:
        if field in player:
            del player[field]
            cleaned = True
            
    if cleaned:
        await save_player(player)
        await update.message.reply_text(f"✅ Removed IPL data for **{esc(player['name'])}**.", parse_mode="Markdown")
        logger.info(f"Admin {update.effective_user.id} removed IPL data for {player['name']}")
    else:
        await update.message.reply_text(f"⚠️ **{esc(player['name'])}** has no IPL data to remove.", parse_mode="Markdown")



async def handle_clearcache(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /clearcache
    Manually clears the player data cache.
    """
    logger.info(f"Command /clearcache invoked by {update.effective_user.id}")
    if not await check_admin(update): return
    
    from database import clear_player_cache
    clear_player_cache()
    
    await update.message.reply_text("✅ Player cache cleared successfully.", parse_mode="Markdown")

async def remove_player(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /removeplayer player_id=IND_KOHLI
    """
    if not update.effective_message: return
    if not await check_admin(update): return

    message = update.effective_message
    raw_text = message.text or message.caption or ""
    import re
    text = re.sub(r'^/removeplayer(@\w+)?\s*', '', raw_text, flags=re.IGNORECASE).strip()
    if not text:
        await message.reply_text("**Usage:**\n`/removeplayer player_id=ID`", parse_mode="Markdown")
        return
        
    try:
        player_id = text.split('=')[1].strip() if '=' in text else text.strip()
        from database import delete_player, get_player
        
        p = await get_player(player_id)
        if not p:
            # Fallback: Try by name
            from database import get_player_by_name
            p = await get_player_by_name(player_id) # player_id variable holds the search text here
            
            if not p:
                await message.reply_text(f"❌ Player not found by ID or Name: '{player_id}'")
                return
            
            # Found by name, update player_id to the actual ID found
            player_id = p['player_id']

        if await delete_player(player_id):
            await message.reply_text(f"✅ Player *{esc(p['name'])}* (`{player_id}`) has been removed.", parse_mode="Markdown")
        else:
            await message.reply_text("❌ Failed to remove player (DB Error).")
            
    except Exception as e:
        await message.reply_text(f"Error: {e}")



async def _render_player_stats(p: dict, message, query=None):
    """Renders player stats card with HTML formatting and proper banner/photo delivery."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    import html as _html

    stats = p.get('stats', {})
    sport = p.get('sport', 'cricket')
    cards = p.get('cards', {})
    RARITY_EMOJI = {'common': '⚪', 'rare': '🔵', 'epic': '🟣', 'legend': '🟡'}
    p_name_esc = _html.escape(p.get('name', 'Player'))

    # ── WWE ──────────────────────────────────────────────────────────────────
    if sport == 'wwe':
        ws = stats.get('wwe', {})
        def w(k): return ws.get(k, 'N/A')
        card_wwe = cards.get('wwe')
        if card_wwe and 'ovr' in card_wwe:
            r = card_wwe.get('rarity', 'common').lower()
            cat_wwe = f"\n\n🃏 <b>Card Catalog:</b>\n  WWE: OVR {card_wwe.get('ovr')} | {RARITY_EMOJI.get(r, '⚪')} {r.title()}"
        else:
            cat_wwe = "\n\n🃏 <b>Card Catalog:</b>\n  WWE: Not added yet"
        msg_html = (
            f"🤼 <b>{p_name_esc}</b> (WWE)\n"
            f"━━━━━━━━━━━━━━━\n"
            f"💪 Power:        {w('power')}\n"
            f"⚡ Speed:        {w('speed')}\n"
            f"🧠 Technique:    {w('technique')}\n"
            f"🔋 Stamina:      {w('stamina')}\n"
            f"🛡 Durability:  {w('durability')}\n"
            f"🎤 Charisma:     {w('charisma')}\n"
            f"🥊 Aggression:   {w('aggression')}\n"
            f"📋 Intelligence: {w('intelligence')}\n"
            f"🪂 Aerial:       {w('aerial')}\n"
            f"🔒 Submission:   {w('submission')}"
            f"{cat_wwe}"
        )
        img_url = p.get('wwe_image_url') or p.get('image_url')
        img_file = p.get('image_file_id') or p.get('wwe_image_url')
        kb = None

    # ── FIFA ─────────────────────────────────────────────────────────────────
    elif sport in ('football', 'fifa'):
        fs = stats.get('fifa', {})
        def f(k): return fs.get(k, 0)
        card_fifa = cards.get('fifa')
        if card_fifa and 'ovr' in card_fifa:
            r = card_fifa.get('rarity', 'common').lower()
            cat_fifa = f"\n\n🃏 <b>Card Catalog:</b>\n  FIFA: OVR {card_fifa.get('ovr')} | {RARITY_EMOJI.get(r, '⚪')} {r.title()}"
        else:
            cat_fifa = "\n\n🃏 <b>Card Catalog:</b>\n  FIFA: Not added yet"
        pos_esc = _html.escape(', '.join(p.get('positions', [])))
        msg_html = (
            f"⚽ <b>{p_name_esc}</b> (FIFA)\n"
            f"🏅 Overall: {p.get('overall', 'N/A')}  "
            f"📍 {pos_esc}\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🏃 ST: {f('ST')}  CF: {f('CF')}  GK: {f('GK')}\n"
            f"🎯 LW: {f('LW')}  RW: {f('RW')}  CAM: {f('CAM')}\n"
            f"🧠 CM: {f('CM')}  CDM: {f('CDM')}\n"
            f"🛡 CB: {f('CB')}  LB: {f('LB')}  RB: {f('RB')}"
            f"{cat_fifa}"
        )
        img_url = p.get('fifa_image_url') or p.get('image_url')
        img_file = p.get('image_file_id') or p.get('fifa_image_url')
        kb = None

    # ── PKL / Kabaddi ────────────────────────────────────────────────────────
    elif sport in ('kabaddi', 'pkl'):
        ps = stats.get('pkl', {})
        def k(key): return ps.get(key, 'N/A')
        card_pkl = cards.get('pkl')
        if card_pkl and 'ovr' in card_pkl:
            r = card_pkl.get('rarity', 'common').lower()
            cat_pkl = f"\n\n🃏 <b>Card Catalog:</b>\n  PKL: OVR {card_pkl.get('ovr')} | {RARITY_EMOJI.get(r, '⚪')} {r.title()}"
        else:
            cat_pkl = "\n\n🃏 <b>Card Catalog:</b>\n  PKL: Not added yet"
        msg_html = (
            f"🤸 <b>{p_name_esc}</b> (PKL)\n"
            f"━━━━━━━━━━━━━━━\n"
            f"⚔️ Captain:        {k('captain')}\n"
            f"🏃 Raider:         {k('raider')}\n"
            f"🛡️ Left Defender:  {k('left_defender')}\n"
            f"🛡️ Right Defender: {k('right_defender')}\n"
            f"🧠 All Rounder:    {k('all_rounder')}"
            f"{cat_pkl}"
        )
        img_url = p.get('cards', {}).get('pkl', {}).get('image') or p.get('pkl_image_url') or p.get('image_url')
        img_file = p.get('image_file_id') or img_url
        kb = None

    # ── Cricket ───────────────────────────────────────────────────────────────
    else:
        roles = p.get('roles', [])
        roles_up = [r.upper() for r in roles]
        has_wk = "WK" in roles_up
        has_def = "DEFENCE" in roles_up

        def format_stats(data):
            if not data: return "N/A"
            if isinstance(data, int): return str(data)
            def g(key): return data.get(key, 'N/A')
            parts = [
                f"🧠 Captain: {g('leadership')}",
                f"🏏 Top:     {g('batting_power')}",
                f"🛡 Middle:  {g('batting_control')}",
            ]
            if has_def: parts.append(f"🧱 Defence:  {g('batting_defence')}")
            if has_wk:  parts.append(f"🧤 WK:       {g('wicket_keeping')}")
            parts += [
                f"✨ All Round: {g('all_round')}",
                f"💥 Finisher:  {g('finishing')}",
                f"⚡ Pacer:     {g('bowling_pace')}",
                f"🌀 Spinner:   {g('bowling_spin')}",
                f"🤾 Fielding:  {g('fielding')}",
            ]
            return "\n".join(parts)

        intl_display = format_stats(stats.get('odi', {}))
        cat_lines = ["\n\n🃏 <b>Card Catalog:</b>"]
        for label, fmt_key in [('IPL', 'ipl'), ('ODI', 'odi'), ('Test', 'test')]:
            c_info = cards.get(fmt_key)
            if c_info and 'ovr' in c_info:
                r = c_info.get('rarity', 'common').lower()
                emoji = RARITY_EMOJI.get(r, '⚪')
                cat_lines.append(f"  {label}: OVR {c_info.get('ovr')} | {emoji} {r.title()}")
            else:
                cat_lines.append(f"  {label}: Not added yet")
        card_cat_html = "\n".join(cat_lines)

        roles_clean = _html.escape(', '.join(roles))
        msg_html = (
            f"📊 <b>{p_name_esc}</b>\n"
            f"<i>ODI Stats</i>\n"
            f"{intl_display}\n\n"
            f"Roles: {roles_clean}"
            f"{card_cat_html}"
        )

        btn_row = [InlineKeyboardButton("🏏 IPL Stats", callback_data=f"view_ipl_{p['player_id']}")]
        if p.get('stats', {}).get('test'):
            btn_row.append(InlineKeyboardButton("🧪 Test Stats", callback_data=f"view_test_{p['player_id']}"))
        kb = InlineKeyboardMarkup([btn_row])

        img_url = p.get('odi_image_url') or p.get('image_url') or p.get('ipl_image_url')
        img_file = p.get('image_file_id') or p.get('odi_image_url')

    # ── Delivery ─────────────────────────────────────────────────────────────
    if query:
        # User clicked a button from the selection menu
        if img_url and str(img_url).startswith("http"):
            try:
                href_text = f'<a href="{img_url}">&#8205;</a>' + msg_html
                await query.edit_message_text(href_text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=False)
                return
            except Exception:
                pass
        if img_file and not str(img_file).startswith("http"):
            try:
                await query.message.reply_photo(photo=img_file, caption=msg_html, reply_markup=kb, parse_mode="HTML")
                try:
                    await query.message.delete()
                except Exception:
                    pass
                return
            except Exception:
                pass
        try:
            await query.edit_message_text(msg_html, reply_markup=kb, parse_mode="HTML")
        except Exception:
            if query.message:
                await query.message.reply_text(msg_html, reply_markup=kb, parse_mode="HTML")
    else:
        # Regular command invocation
        if img_url and str(img_url).startswith("http"):
            try:
                href_text = f'<a href="{img_url}">&#8205;</a>' + msg_html
                await message.reply_text(href_text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=False)
                return
            except Exception:
                pass
        if img_file:
            try:
                await message.reply_photo(photo=img_file, caption=msg_html, reply_markup=kb, parse_mode="HTML")
                return
            except Exception:
                pass
        await message.reply_text(msg_html, reply_markup=kb, parse_mode="HTML")


async def handle_view_player_stats_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles admin clicking a specific player from the /stats disambiguation buttons."""
    query = update.callback_query
    if not query:
        return
    from utils.permissions import can_manage_bot
    if not await can_manage_bot(update.effective_user.id):
        from utils.rate_limit import safe_answer_unauthorized
        await safe_answer_unauthorized(query, "⛔ This action is restricted to Bot Admins.")
        return

    data = query.data or ""
    player_id = data.split("vstats_", 1)[1] if "vstats_" in data else None
    if not player_id:
        await query.answer("Invalid player ID.", show_alert=True)
        return

    from database import get_player
    p = await get_player(player_id)
    if not p:
        await query.answer("❌ Player not found.", show_alert=True)
        return

    try:
        await query.answer()
    except Exception:
        pass

    await _render_player_stats(p, message=query.message, query=query)


async def get_player_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/stats Player Name [sport=wwe|cricket|football|pkl]"""
    if not update.effective_message: return
    if not await check_admin(update): return

    message = update.effective_message
    raw_text = message.text or message.caption or ""
    import re
    import html as _html
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    text = re.sub(r'^/stats(@\w+)?\s*', '', raw_text, flags=re.IGNORECASE).strip()
    if not text:
        await message.reply_text(
            "**Usage:** `/stats Player Name` or `/stats Player Name sport=pkl`",
            parse_mode="Markdown"
        )
        return

    # Parse optional sport= flag
    sport_match = re.search(r'\bsport=(\w+)', text, re.IGNORECASE)
    sport_filter = sport_match.group(1).lower() if sport_match else None
    if sport_filter == 'fifa': sport_filter = 'football'
    if sport_filter in ('pkl', 'kabadi'): sport_filter = 'kabaddi'
    if sport_match:
        text = re.sub(r'\s*\bsport=\S+', '', text, flags=re.IGNORECASE).strip()

    from database import search_players_by_name
    results = await search_players_by_name(text, sport_filter)
    
    if not results:
        hint = f" (sport={sport_filter})" if sport_filter else ""
        await message.reply_text(
            f"❌ Player matching `{esc(text)}`{hint} not found.", parse_mode="Markdown"
        )
        return
        
    if len(results) > 1:
        exact_matches = [r for r in results if r['name'].lower() == text.lower()]
        if len(exact_matches) == 1:
            p = exact_matches[0]
        else:
            SPORT_LABELS = {
                'cricket': ('🏏', 'Cricket'),
                'kabaddi': ('🤸', 'PKL'),
                'football': ('⚽', 'FIFA'),
                'wwe': ('🤼', 'WWE'),
            }
            buttons = []
            target_list = exact_matches if len(exact_matches) > 1 else results
            for r in target_list[:8]:
                sp = r.get('sport', 'cricket')
                s_icon, s_name = SPORT_LABELS.get(sp, ('🏏', 'Cricket'))
                btn_label = f"{s_icon} {r['name']} ({s_name})"
                buttons.append([InlineKeyboardButton(btn_label, callback_data=f"vstats_{r['player_id']}")])

            header = (
                f"🔍 <b>Multiple players found matching</b> <code>{_html.escape(text)}</code>:\n\n"
                f"Tap a player below to view their stats:"
            )
            if len(target_list) > 8:
                header += f"\n<i>(Showing first 8 of {len(target_list)} matches)</i>"

            await message.reply_text(
                header,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML"
            )
            return
    else:
        p = results[0]

    await _render_player_stats(p, message=message)




async def handle_view_ipl_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
    import html as _html
    query = update.callback_query
    player_id = query.data.split('_', 2)[2] # view_ipl_ID
    
    from database import get_player
    p = await get_player(player_id)
    if not p:
        await query.answer("Player not found", show_alert=True)
        return
        
    # Check IPL Stats
    stats = p.get('stats', {}).get('ipl', {})
    if not stats:
        await query.answer("No IPL Stats available", show_alert=True)
        return

    # Check IPL Roles
    ipl_roles = p.get('ipl_roles', p.get('roles', []))
    
    # Format Stats
    def format_stats_local(data):
        if isinstance(data, int): return str(data)
        parts = []
        parts.append(f"🧠 Cap: {data.get('leadership', 'N/A')}")
        parts.append(f"🏏 Top: {data.get('batting_power', 'N/A')}")
        parts.append(f"🛡️ Mid: {data.get('batting_control', 'N/A')}")
        if "DEFENCE" in [r.upper() for r in ipl_roles]: parts.append(f"🧱 Def: {data.get('batting_defence', 'N/A')}")
        if "WK" in [r.upper() for r in ipl_roles]: parts.append(f"🧤 WK: {data.get('wicket_keeping', 'N/A')}")
        parts.append(f"💥 Fin: {data.get('finishing', 'N/A')}")
        parts.append(f"⚡ Pace: {data.get('bowling_pace', 'N/A')}")
        parts.append(f"🌀 Spin: {data.get('bowling_spin', 'N/A')}")
        parts.append(f"✨ All: {data.get('all_round', 'N/A')}")
        parts.append(f"👟 Field: {data.get('fielding', 'N/A')}")
        return "\n".join(parts)

    stats_display = format_stats_local(stats)
    p_name_safe = _html.escape(p.get('name', 'Player'))
    roles_safe = _html.escape(', '.join(ipl_roles))
    
    text_html = (
        f"📊 <b>{p_name_safe}</b>\n"
        f"<i>IPL Stats</i>\n"
        f"{stats_display}\n\n"
        f"Roles: {roles_safe}"
    )
    
    # Navigation buttons
    keyboard = [[InlineKeyboardButton("🔙 Back to ODI", callback_data=f"view_odi_{player_id}")]]
    if p.get('stats', {}).get('test'):
        keyboard[0].append(InlineKeyboardButton("🧪 Test Stats", callback_data=f"view_test_{player_id}"))
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    img_url = p.get('ipl_image_url') or p.get('image_url') or p.get('odi_image_url')
    has_web_url = bool(img_url and str(img_url).startswith('http'))
    is_photo = bool(query.message and query.message.photo)
    
    try:
        if not is_photo and has_web_url:
            href_text = f'<a href="{img_url}">&#8205;</a>' + text_html
            await query.edit_message_text(href_text, reply_markup=reply_markup, parse_mode="HTML", disable_web_page_preview=False)
        elif is_photo:
            fallback_img = p.get('ipl_image_file_id') or p.get('image_file_id') or img_url
            if fallback_img:
                await query.message.edit_media(
                    media=InputMediaPhoto(media=fallback_img, caption=text_html, parse_mode="HTML"),
                    reply_markup=reply_markup
                )
            else:
                await query.edit_message_caption(caption=text_html, reply_markup=reply_markup, parse_mode="HTML")
        else:
            await query.edit_message_text(text_html, reply_markup=reply_markup, parse_mode="HTML")
    except Exception as e:
        logger.error(f"IPL View Edit Error: {e}")
        try:
            await query.edit_message_text(text_html, reply_markup=reply_markup, parse_mode="HTML")
        except Exception:
            pass
    try:
        await query.answer()
    except Exception:
        pass

async def handle_view_odi_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Called when user clicks 'Back to ODI' from IPL/Test view."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
    import html as _html
    query = update.callback_query
    player_id = query.data.split('_', 2)[2]

    from database import get_player
    p = await get_player(player_id)
    if not p:
        await query.answer("Player not found", show_alert=True)
        return

    stats = p.get('stats', {}).get('odi', {})
    roles = p.get('roles', [])
    roles_up = [r.upper() for r in roles]
    has_wk  = "WK" in roles_up
    has_def = "DEFENCE" in roles_up

    # Same format_stats as /stats command
    def format_stats(data):
        if not data:              return "N/A"
        if isinstance(data, int): return str(data)
        def g(k): return data.get(k, 'N/A')
        parts = [
            f"🧠 Captain: {g('leadership')}",
            f"🏏 Top:     {g('batting_power')}",
            f"🛡 Middle: {g('batting_control')}",
        ]
        if has_def: parts.append(f"🧱 Defence:  {g('batting_defence')}")
        if has_wk:  parts.append(f"🧤 WK:       {g('wicket_keeping')}")
        parts += [
            f"✨ All Round: {g('all_round')}",
            f"💥 Finisher:  {g('finishing')}",
            f"⚡ Pacer:     {g('bowling_pace')}",
            f"🌀 Spinner:   {g('bowling_spin')}",
            f"🤾 Fielding:  {g('fielding')}",
        ]
        return "\n".join(parts)

    intl_display = format_stats(stats)
    p_name_safe = _html.escape(p.get('name', 'Player'))
    roles_safe = _html.escape(', '.join(roles))

    # Card Catalog info
    cards = p.get('cards', {})
    RARITY_EMOJI = {'common': '⚪', 'rare': '🔵', 'epic': '🟣', 'legend': '🟡'}
    cat_lines = ["\n\n🃏 <b>Card Catalog:</b>"]
    for label, fmt_key in [('IPL', 'ipl'), ('ODI', 'odi'), ('Test', 'test')]:
        c_info = cards.get(fmt_key)
        if c_info and 'ovr' in c_info:
            r = c_info.get('rarity', 'common').lower()
            emoji = RARITY_EMOJI.get(r, '⚪')
            cat_lines.append(f"  {label}: OVR {c_info.get('ovr')} | {emoji} {r.title()}")
        else:
            cat_lines.append(f"  {label}: Not added yet")
    card_cat_html = "\n".join(cat_lines)

    text_html = (
        f"📊 <b>{p_name_safe}</b>\n"
        f"<i>ODI Stats</i>\n"
        f"{intl_display}\n\n"
        f"Roles: {roles_safe}"
        f"{card_cat_html}"
    )

    btn_row = [InlineKeyboardButton("🏏 IPL Stats", callback_data=f"view_ipl_{player_id}")]
    if p.get('stats', {}).get('test'):
        btn_row.append(InlineKeyboardButton("🧪 Test Stats", callback_data=f"view_test_{player_id}"))
    kb = InlineKeyboardMarkup([btn_row])

    img_url = p.get('odi_image_url') or p.get('image_url') or p.get('ipl_image_url')
    has_web_url = bool(img_url and str(img_url).startswith('http'))
    is_photo = bool(query.message and query.message.photo)

    try:
        if not is_photo and has_web_url:
            href_text = f'<a href="{img_url}">&#8205;</a>' + text_html
            await query.edit_message_text(href_text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=False)
        elif is_photo:
            fallback_img = p.get('image_file_id') or img_url
            if fallback_img:
                await query.message.edit_media(
                    media=InputMediaPhoto(media=fallback_img, caption=text_html, parse_mode="HTML"),
                    reply_markup=kb
                )
            else:
                await query.edit_message_caption(caption=text_html, reply_markup=kb, parse_mode="HTML")
        else:
            await query.edit_message_text(text_html, reply_markup=kb, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"handle_view_odi_callback edit error: {e}")
        try:
            await query.edit_message_text(text_html, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass
    try:
        await query.answer()
    except Exception:
        pass


async def handle_view_test_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Called when user clicks 'Test Stats' button."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
    import html as _html
    query = update.callback_query
    player_id = query.data.split('_', 2)[2]  # view_test_ID
    from database import get_player
    p = await get_player(player_id)
    if not p:
        await query.answer("Player not found", show_alert=True)
        return
    stats = p.get('stats', {}).get('test', {})
    if not stats:
        await query.answer("No Test Stats available", show_alert=True)
        return
    test_roles = p.get('test_roles') or []
    def fmt(data):
        if isinstance(data, int): return str(data)
        parts = []
        parts.append(f"🧠 Cap: {data.get('leadership', 'N/A')}")
        parts.append(f"🏏 Top: {data.get('batting_power', 'N/A')}")
        parts.append(f"🛡️ Mid: {data.get('batting_control', 'N/A')}")
        parts.append(f"🧱 Def: {data.get('batting_defence', 'N/A')}")
        if "WK" in [r.upper() for r in test_roles]: parts.append(f"🧤 WK: {data.get('wicket_keeping', 'N/A')}")
        parts.append(f"✨ All: {data.get('all_round', 'N/A')}")
        parts.append(f"⚡ Pace: {data.get('bowling_pace', 'N/A')}")
        parts.append(f"🌀 Spin: {data.get('bowling_spin', 'N/A')}")
        parts.append(f"👟 Field: {data.get('fielding', 'N/A')}")
        return '\n'.join(parts)
    
    p_name_safe = _html.escape(p.get('name', 'Player'))
    roles_safe = _html.escape(', '.join(test_roles)) if test_roles else 'None'
    text_html = (
        f"🏏 <b>{p_name_safe}</b>\n"
        f"<i>Test Stats</i>\n"
        f"{fmt(stats)}\n\n"
        f"Roles: {roles_safe}"
    )
    keyboard = [[InlineKeyboardButton("🔙 Back to ODI", callback_data=f"view_odi_{player_id}")]]
    if p.get('stats', {}).get('ipl'):
        keyboard[0].insert(0, InlineKeyboardButton("🏏 IPL Stats", callback_data=f"view_ipl_{player_id}"))
    reply_markup = InlineKeyboardMarkup(keyboard)

    img_url = p.get('test_image_url') or p.get('image_url') or p.get('odi_image_url')
    has_web_url = bool(img_url and str(img_url).startswith('http'))
    is_photo = bool(query.message and query.message.photo)

    try:
        if not is_photo and has_web_url:
            href_text = f'<a href="{img_url}">&#8205;</a>' + text_html
            await query.edit_message_text(href_text, reply_markup=reply_markup, parse_mode="HTML", disable_web_page_preview=False)
        elif is_photo:
            fallback_img = p.get('test_image_url') or p.get('image_file_id') or img_url
            if fallback_img:
                await query.message.edit_media(media=InputMediaPhoto(media=fallback_img, caption=text_html, parse_mode='HTML'), reply_markup=reply_markup)
            else:
                await query.message.edit_caption(caption=text_html, parse_mode='HTML', reply_markup=reply_markup)
        else:
            await query.edit_message_text(text_html, reply_markup=reply_markup, parse_mode="HTML")
    except Exception as e:
        logger.warning(f"handle_view_test_callback error: {e}")
        try:
            await query.edit_message_text(text_html, reply_markup=reply_markup, parse_mode="HTML")
        except Exception:
            pass
    try:
        await query.answer()
    except Exception:
        pass







async def reset_matches(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin(update): return
    from database import clear_all_matches
    from game.state import clear_match_cache
    await clear_all_matches()
    clear_match_cache()
    await update.message.reply_text("✅ All active matches have been cleared from the database and memory.")

async def modify_stat_generic(update: Update, context: ContextTypes.DEFAULT_TYPE, stat_key: str, command_name: str):
    """
    Generic helper to modify a stat.
    Syntax: /command PlayerName +10
    """
    if not await check_admin(update): return

    text = update.message.text.replace(f'/{command_name}', '').strip()
    
    # Simple regex to split Name and Value
    # Assumes value is at the end like "+10" or "-5" or "50"
    import re
    match = re.search(r'^(.*)\s+([+-]?\d+)$', text)
    
    if not match:
        await update.message.reply_text(
            f"⚠️ **Invalid Syntax**\n\n"
            f"Usage: `/{command_name} Player Name +10`\n"
            f"Example: `/{command_name} Dhoni +5` or `/{command_name} Kohli -2`",
            parse_mode="Markdown"
        )
        return
    
    player_name = match.group(1).strip()
    delta = int(match.group(2))
    
    from database import get_player_by_name, save_player
    p = await get_player_by_name(player_name)
    
    if not p:
        await update.message.reply_text(f"❌ Player '{player_name}' not found.")
        return
        
    # Update Stats
    stats = p.get('stats', {})
    modes = ['ipl', 'odi'] if stat_key == 'finishing' else ['ipl', 'odi', 'test']
    
    changes = []
    
    for mode in modes:
        if mode not in stats: stats[mode] = {}
        
        # Get current value (default 50)
        current = stats[mode].get(stat_key, 50)
        
        # Handle int/string issues just in case
        if isinstance(current, str) and current.isdigit(): current = int(current)
        
        new_val = max(1, min(100, current + delta)) # Clamp 1-100
        stats[mode][stat_key] = new_val
        
        changes.append(f"{mode.upper()}: {current} -> {new_val}")
        
    p['stats'] = stats
    await save_player(p)
    
    await update.message.reply_text(
        f"✅ Updated {p['name']} ({stat_key})\n"
        f"{' | '.join(changes)}"
    )

async def change_cap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "leadership", "changecap")

async def change_wk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "wicket_keeping", "changewk")

async def change_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "batting_power", "changetop")

async def change_middle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "batting_control", "changemiddle")

async def change_defence(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "batting_defence", "changedefence")

async def change_pacer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "bowling_pace", "changepacer")
    
async def change_spinner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "bowling_spin", "changespinner")
    
async def change_allrounder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "all_round", "changeallrounder")
    
async def change_finisher(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "finishing", "changefinisher")

async def change_fielder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await modify_stat_generic(update, context, "fielding", "changefielder")

async def add_mod_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /mod 123456789
    Restricted to OWNER only.
    """
    if not await check_owner(update): return
    
    try:
        target_id = int(context.args[0])
        await add_mod(target_id)
        await update.message.reply_text(f"✅ User `{target_id}` is now a Moderator.", parse_mode="Markdown")
    except (IndexError, ValueError):
        await update.message.reply_text("Usage: `/mod <user_id>`", parse_mode="Markdown")

async def remove_mod_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /unmod 123456789
    Restricted to OWNER only.
    """
    if not await check_owner(update): return
    
    try:
        target_id = int(context.args[0])
        await remove_mod(target_id)
        await update.message.reply_text(f"✅ User `{target_id}` removed from Moderators.", parse_mode="Markdown")
    except (IndexError, ValueError):
        await update.message.reply_text("Usage: `/unmod <user_id>`", parse_mode="Markdown")

async def set_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setstats Name [sport=wwe|cricket|fifa|pkl] [format=all|ipl|odi|test] stat=value ..."""
    if not update.effective_message: return
    if not await check_admin(update): return

    message = update.effective_message
    raw_text = message.text or message.caption or ""
    import re
    text = re.sub(r'^/setstats(@\w+)?\s*', '', raw_text, flags=re.IGNORECASE).strip()
    if not text:
        await message.reply_text(
            "**Usage:**\n"
            "`/setstats Name format=ipl cap=90 top=85`\n"
            "`/setstats Name format=odi cap=90 top=85`\n"
            "`/setstats Name format=test cap=90 top=85`\n"
            "`/setstats Name sport=wwe power=95 speed=80`\n"
            "`/setstats Name sport=pkl raider=90 cap=85`\n"
            "`/setstats Name sport=fifa overall=90 st=92`\n"
            "Cricket keys: cap, wk, top, mid, def, all, pacer, spin, fin, field\n"
            "WWE keys: power, speed, tech, stamina, dur, char, agg, intel, aerial, sub\n"
            "PKL keys: cap, raider, ldef, rdef, ar\n"
            "FIFA keys: overall, st, cf, gk, lw, rw, cam, cm, cdm, cb, lb, rb",
            parse_mode="Markdown"
        )
        return

    # Parse key=value pairs — name is everything without '='
    parts = text.split()
    name_parts, kwargs = [], {}
    for part in parts:
        if '=' in part:
            k, v = part.split('=', 1)
            kwargs[k.lower()] = v
        else:
            name_parts.append(part)

    player_name = " ".join(name_parts)
    if not player_name:
        await message.reply_text("❌ Player name missing.", parse_mode="Markdown")
        return

    sport_filter = kwargs.pop('sport', None)
    if sport_filter:
        sport_filter = sport_filter.lower()
        if sport_filter == 'fifa': sport_filter = 'football'
        if sport_filter in ('pkl', 'kabadi'): sport_filter = 'kabaddi'

    if not any(k != 'format' for k in kwargs):
        await message.reply_text(
            "⚠️ No stat values provided. Example: `/setstats Sachin cap=90`",
            parse_mode="Markdown"
        )
        return

    p = await _resolve_player_or_prompt(
        message,
        update.effective_user.id,
        player_name,
        sport_filter,
        {"type": "setstats", "kwargs": kwargs},
        action_label="update their stats",
    )
    if not p:
        return

    _, resp_text, use_md = await _apply_set_stats(p, kwargs)
    await message.reply_text(resp_text, parse_mode="Markdown" if use_md else None)



async def check_role_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/check [role/stat] [mode] — paginated, 30/page"""
    if not await check_admin(update): return

    args = context.args
    if not args or len(args) < 2:
        await update.message.reply_text(
            "Usage: `/check [role/stat] [mode]`\n\n"
            "• FIFA: `/check lb fifa` • `/check st fifa` • `/check overall fifa`\n"
            "• PKL: `/check raider pkl` • `/check ldef pkl` • `/check cap pkl`\n"
            "• Cricket: `/check middle odi` • `/check wk ipl` • `/check pacer test`\n"
            "• WWE: `/check power wwe` • `/check sub wwewomen`",
            parse_mode="Markdown"
        )
        return

    role_query = args[0].lower()
    mode       = args[1].lower()
    await _render_check(update, None, role_query, mode, 0)


async def _render_check(update, cb_query, role_query: str, mode: str, page: int):
    """Shared renderer for /check command and its pagination callbacks."""
    PAGE_SIZE = 30
    from database import get_db
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    db = get_db()

    # ── FIFA ─────────────────────────────────────────────────────────────
    if mode in ("fifa", "football"):
        fifa_alias = {
            "st": "ST", "cf": "CF", "st/cf": "ST/CF", "gk": "GK",
            "lw": "LW", "rw": "RW", "cam": "CAM", "cm": "CM",
            "cdm": "CDM", "cb": "CB", "lb": "LB", "rb": "RB",
            "overall": "overall", "ovr": "overall",
        }
        stat_key = fifa_alias.get(role_query)
        if not stat_key:
            err = (
                f"❌ Unknown FIFA position/stat: `{role_query}`\n"
                "Available: `overall`, `st`, `cf`, `st/cf`, `gk`, `lw`, `rw`, `cam`, `cm`, `cdm`, `cb`, `lb`, `rb`"
            )
            if cb_query: await cb_query.edit_message_text(err, parse_mode="Markdown")
            else:        await update.message.reply_text(err, parse_mode="Markdown")
            return

        if stat_key == "overall":
            cursor = db.players.find(
                {"sport": "football", "overall": {"$gt": 0}},
                {"name": 1, "overall": 1, "_id": 0}
            )
            docs = [d async for d in cursor]
            results = [(d["name"], d.get("overall", 0)) for d in docs]
            display_label = "Overall (FIFA)"
        elif stat_key == "ST/CF":
            cursor = db.players.find(
                {"sport": "football"},
                {"name": 1, "stats.fifa.ST": 1, "stats.fifa.CF": 1, "_id": 0}
            )
            docs = [d async for d in cursor]
            results = [
                (d["name"], max(d.get("stats", {}).get("fifa", {}).get("ST", 0), d.get("stats", {}).get("fifa", {}).get("CF", 0)))
                for d in docs
            ]
            results = [r for r in results if r[1] > 0]
            display_label = "ST/CF (FIFA)"
        else:
            cursor = db.players.find(
                {"sport": "football", f"stats.fifa.{stat_key}": {"$gt": 0}},
                {"name": 1, f"stats.fifa.{stat_key}": 1, "_id": 0}
            )
            docs = [d async for d in cursor]
            results = [(d["name"], d.get("stats", {}).get("fifa", {}).get(stat_key, 0)) for d in docs]
            display_label = f"{stat_key} (FIFA)"
        results.sort(key=lambda x: x[1], reverse=True)

    # ── PKL / Kabaddi ────────────────────────────────────────────────────
    elif mode in ("pkl", "kabaddi"):
        pkl_alias = {
            "cap": "captain", "captain": "captain",
            "raider": "raider", "raid": "raider",
            "ldef": "left_defender", "left_defender": "left_defender", "leftdefender": "left_defender",
            "rdef": "right_defender", "right_defender": "right_defender", "rightdefender": "right_defender",
            "ar": "all_rounder", "all_rounder": "all_rounder", "allrounder": "all_rounder",
        }
        stat_key = pkl_alias.get(role_query)
        if not stat_key:
            err = (
                f"❌ Unknown PKL role/stat: `{role_query}`\n"
                "Available: `captain` (cap), `raider`, `left_defender` (ldef), `right_defender` (rdef), `all_rounder` (ar)"
            )
            if cb_query: await cb_query.edit_message_text(err, parse_mode="Markdown")
            else:        await update.message.reply_text(err, parse_mode="Markdown")
            return

        cursor = db.players.find(
            {"sport": {"$in": ["pkl", "kabaddi"]}, f"stats.pkl.{stat_key}": {"$gt": 0}},
            {"name": 1, f"stats.pkl.{stat_key}": 1, "_id": 0}
        )
        docs = [d async for d in cursor]
        results = [(d["name"], d.get("stats", {}).get("pkl", {}).get(stat_key, 0)) for d in docs]
        results.sort(key=lambda x: x[1], reverse=True)
        pkl_clean = stat_key.replace("_", " ").title()
        display_label = f"{pkl_clean} (PKL)"

    # ── WWE ──────────────────────────────────────────────────────────────
    elif mode in ("wwe", "wwemen", "wwewomen", "wwe_women"):
        wwe_alias = {
            "power": "power", "speed": "speed",
            "technique": "technique", "tech": "technique",
            "stamina": "stamina", "stam": "stamina",
            "durability": "durability", "dur": "durability",
            "charisma": "charisma", "char": "charisma",
            "aggression": "aggression", "agg": "aggression",
            "intelligence": "intelligence", "intel": "intelligence",
            "aerial": "aerial",
            "submission": "submission", "sub": "submission",
        }
        stat_key = wwe_alias.get(role_query)
        if not stat_key:
            err = (f"❌ Unknown WWE stat: `{role_query}`\n"
                   "Available: power, speed, technique, stamina, durability, "
                   "charisma, aggression, intelligence, aerial, submission")
            if cb_query: await cb_query.edit_message_text(err, parse_mode="Markdown")
            else:        await update.message.reply_text(err, parse_mode="Markdown")
            return

        if mode in ("wwewomen", "wwe_women"):
            q = {"sport": "wwe", "gender": "female", f"stats.wwe.{stat_key}": {"$gt": 0}}
            display_label = f"{stat_key.capitalize()} (WWE Women)"
        elif mode == "wwemen":
            q = {"sport": "wwe", "gender": {"$ne": "female"}, f"stats.wwe.{stat_key}": {"$gt": 0}}
            display_label = f"{stat_key.capitalize()} (WWE Men)"
        else:
            q = {"sport": "wwe", f"stats.wwe.{stat_key}": {"$gt": 0}}
            display_label = f"{stat_key.capitalize()} (WWE)"

        cursor = db.players.find(q, {"name": 1, f"stats.wwe.{stat_key}": 1, "_id": 0})
        docs = [d async for d in cursor]
        results = [(d["name"], d.get("stats", {}).get("wwe", {}).get(stat_key, 0)) for d in docs]
        results.sort(key=lambda x: x[1], reverse=True)

    # ── Cricket / IPL / ODI / Test ───────────────────────────────────────
    elif mode in ("odi", "intl", "ipl", "test"):
        db_mode = "odi" if mode in ("odi", "intl") else mode
        from config import ROLE_STATS_MAP
        alias_map = {
            "hitting": "Top", "batting": "Top", "pace": "Pacer",
            "spin": "Spinner", "all": "All Rounder", "allrounder": "All Rounder",
            "field": "Fielder", "fielding": "Fielder", "def": "Defence",
            "defence": "Defence", "middle": "Middle", "mid": "Middle",
            "top": "Top", "wk": "WK", "cap": "Captain", "captain": "Captain",
            "fin": "Finisher", "finisher": "Finisher", "pacer": "Pacer",
            "spinner": "Spinner", "ar": "All Rounder",
        }

        canonical_role = alias_map.get(role_query) or next(
            (r for r in ROLE_STATS_MAP if r.lower() == role_query), None
        )
        if not canonical_role or canonical_role not in ROLE_STATS_MAP:
            err = f"❌ Unknown role: `{role_query}`.\nAvailable: {', '.join(ROLE_STATS_MAP.keys())}"
            if cb_query: await cb_query.edit_message_text(err, parse_mode="Markdown")
            else:        await update.message.reply_text(err, parse_mode="Markdown")
            return

        stat_key = ROLE_STATS_MAP[canonical_role]
        cursor = db.players.find(
            {f"stats.{db_mode}.{stat_key}": {"$gt": 0}},
            {"name": 1, f"stats.{db_mode}.{stat_key}": 1, "_id": 0}
        )
        docs = [d async for d in cursor]
        results = [(d["name"], d.get("stats", {}).get(db_mode, {}).get(stat_key, 0)) for d in docs]
        results.sort(key=lambda x: x[1], reverse=True)
        display_label = f"{canonical_role} ({mode.upper()})"

    else:
        err = "Mode must be `ipl`, `odi`, `test`, `fifa`, `pkl`, or `wwe`."
        if cb_query: await cb_query.edit_message_text(err, parse_mode="Markdown")
        else:        await update.message.reply_text(err, parse_mode="Markdown")
        return

    # ── Pagination ────────────────────────────────────────────────────────
    total       = len(results)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page        = max(0, min(page, total_pages - 1))
    start       = page * PAGE_SIZE
    page_rows   = results[start: start + PAGE_SIZE]

    lines = [f"📊 *{display_label}* — {total} entries\n"]
    for i, (name, score) in enumerate(page_rows, start + 1):
        lines.append(f"{i}. {esc(name)}: *{score}*")
    lines.append(f"\n_Page {page + 1}/{total_pages}_")
    msg = "\n".join(lines)

    buttons = []
    if page > 0:
        buttons.append(InlineKeyboardButton(
            "⬅️ Prev", callback_data=f"chk_{role_query}_{mode}_{page - 1}"
        ))
    if page < total_pages - 1:
        buttons.append(InlineKeyboardButton(
            "Next ➡️", callback_data=f"chk_{role_query}_{mode}_{page + 1}"
        ))
    kb = InlineKeyboardMarkup([buttons]) if buttons else None

    if cb_query:
        await cb_query.edit_message_text(msg, reply_markup=kb, parse_mode="Markdown")
    else:
        await update.message.reply_text(msg, reply_markup=kb, parse_mode="Markdown")


async def handle_check_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /check pagination — callback_data format: chk_ROLE_MODE_PAGE"""
    query = update.callback_query
    await query.answer()
    try:
        parts = query.data.split("_")
        role_query = parts[1]
        page_str = parts[-1]
        mode = "_".join(parts[2:-1])
        await _render_check(update, query, role_query, mode, int(page_str))
    except Exception as e:
        logger.warning(f"check callback parse error: {e}")


async def add_player_wwe(update, context):
    """/add_playerwwe name=Cena image=URL power=95 speed=60 ..."""
    from telegram.ext import ContextTypes
    from telegram import Update
    if not await check_admin(update): return

    import re
    text = update.message.text.replace("/add_playerwwe", "").strip()
    if not text or "=" not in text:
        await update.message.reply_text(
            "**WWE Player Usage:**\n"
            "`/add_playerwwe name=John Cena image=URL power=95 speed=60 "
            "technique=75 stamina=90 durability=95 charisma=98 "
            "aggression=85 intelligence=80 aerial=40 submission=65`",
            parse_mode="Markdown"
        )
        return

    try:
        keys = "name|image|gender|power|speed|technique|stamina|durability|charisma|aggression|intelligence|aerial|submission"
        pattern = rf"({keys})\s*=\s*(.*?)(?=\s+(?:{keys})\s*=|$) "[:-1]
        raw = text + " "
        matches = re.finditer(pattern, raw, re.IGNORECASE | re.DOTALL)
        parsed = {m.group(1).lower(): m.group(2).strip() for m in matches}

        if "name" not in parsed or "image" not in parsed:
            await update.message.reply_text("❌ name= and image= are required.")
            return

        name      = parsed["name"]
        image_url = parsed["image"]
        gender_raw = parsed.get("gender", "male").lower()
        is_female = gender_raw in ("female", "women", "woman")
        gender    = "female" if is_female else "male"

        stat_keys = ["power","speed","technique","stamina","durability",
                     "charisma","aggression","intelligence","aerial","submission"]
        wwe_stats = {}
        for sk in stat_keys:
            try:    wwe_stats[sk] = max(1, min(100, int(parsed.get(sk, 70))))
            except: wwe_stats[sk] = 70

        _, pid = await _resolve_or_make_player_id(
            name, "wwe_women_" if is_female else "wwe_", "wwe"
        )

        msg = await context.bot.send_photo(
            chat_id=update.effective_chat.id,
            photo=image_url, caption=f"Adding WWE: {name}"
        )
        fid = msg.photo[-1].file_id

        from config import POSITIONS_WWE
        from database import save_player
        doc = {
            "player_id": pid, "name": name, "full_name": name,
            "sport": "wwe", "gender": gender, "roles": list(POSITIONS_WWE),
            "stats": {"wwe": wwe_stats},
            "image_file_id": fid, "wwe_image_url": image_url,
        }
        await save_player(doc)
        section_label = "Women's" if is_female else "Men's"
        await update.message.reply_text(
            f"✅ WWE {section_label} Superstar added!\nID: `{pid}`\nName: {esc(name)}",
            parse_mode="Markdown"
        )
    except Exception as e:

        logger.error(f"add_playerwwe error: {e}")
        await update.message.reply_text(f"❌ Error: {e}")


async def remove_player_wwe(update, context):
    """/remove_playerwwe Name"""
    if not await check_admin(update): return
    name = " ".join(context.args).strip() if context.args else ""
    if not name:
        await update.message.reply_text("Usage: /remove_playerwwe Name")
        return
    from database import get_player_by_name_and_sport, delete_player
    p = await get_player_by_name_and_sport(name, "wwe")
    if not p:
        await update.message.reply_text(f"❌ WWE superstar not found: {name}")
        return
    if await delete_player(p["player_id"]):
        await update.message.reply_text(f"✅ Removed {esc(p['name'])} from WWE roster.", parse_mode="Markdown")
    else:
        await update.message.reply_text("❌ DB error removing player.")


async def update_image_wwe(update, context):
    """/update_imagewwe Name URL (or send photo with caption /update_imagewwe Name)"""
    if not await check_admin(update): return
    import re
    msg = update.effective_message
    if not msg:
        return
    raw_text = msg.caption or msg.text or ""
    text = re.sub(r'^/update_imagewwe(@\w+)?\s*', '', raw_text, flags=re.IGNORECASE).strip()

    photo_fid = None
    url = None
    if msg.photo:
        photo_fid = msg.photo[-1].file_id
        name = text
    else:
        parts = text.rsplit(" ", 1)
        if len(parts) < 2 or not parts[1].strip().lower().startswith(("http://", "https://")):
            await msg.reply_text("Usage: /update_imagewwe Name URL (or attach photo with caption)")
            return
        name, url = parts[0].strip(), parts[1].strip()

    if not name:
        await msg.reply_text("Usage: /update_imagewwe Name URL (or attach photo with caption)")
        return

    p = await _resolve_player_or_prompt(
        msg,
        update.effective_user.id,
        name,
        "wwe",
        {"type": "update_image", "format": "wwe", "url": url, "photo_fid": photo_fid},
        action_label="update their WWE image",
        not_found_msg=f"❌ WWE superstar not found: {name}",
    )
    if not p:
        return

    _, resp_text, use_md = await _apply_image_update(
        context.bot, update.effective_chat.id, p, "wwe", url=url, photo_fid=photo_fid
    )
    await msg.reply_text(resp_text, parse_mode="Markdown" if use_md else None)



# ═══════════════════════════════════════════════════════════════════
# MOD MANAGEMENT
# ═══════════════════════════════════════════════════════════════════

async def list_mods_handler(update, context):
    """/mods — Lists all moderator IDs."""
    if not await check_admin(update): return
    from database import get_all_mods
    mod_ids = await get_all_mods()
    if not mod_ids:
        await update.message.reply_text("ℹ️ No moderators found.")
        return
    msg = "*👮 Moderator List*\n"
    for mid in mod_ids:
        msg += f"• `{mid}`\n"
    await update.message.reply_text(msg, parse_mode="Markdown")


# ═══════════════════════════════════════════════════════════════════
# ROLE MANAGEMENT
# ═══════════════════════════════════════════════════════════════════

async def fix_roles_command(update, context):
    """/fix_roles — Alias for /migrate_roles."""
    if not await check_admin(update): return
    await migrate_roles_command(update, context)


async def migrate_roles_command(update, context):
    """/migrate_roles — Normalizes all player roles to canonical names."""
    if not await check_admin(update): return
    from database import get_all_players, save_player
    from config import POSITIONS_T20, POSITIONS_TEST
    players = await get_all_players()
    valid_roles = set(POSITIONS_T20 + POSITIONS_TEST)
    valid_map = {r.lower(): r for r in valid_roles}
    aliases = {
        "hitting": "Top", "batting": "Top", "pace": "Pacer",
        "bowling": "Pacer", "spin": "Spinner",
        "all-rounder": "All Rounder", "all-round": "All Rounder", "all": "All Rounder",
        "fielding": "Fielder", "field": "Fielder",
        "defence": "Defence", "def": "Defence", "middle": "Middle",
        "wk": "WK", "keeper": "WK", "wicketkeeper": "WK",
        "captain": "Captain", "cap": "Captain", "finisher": "Finisher"
    }
    total_updated = cleaned_top_count = 0
    for p in players:
        current_roles = p.get("roles", [])
        new_roles = []
        for r in current_roles:
            rl = r.strip().lower()
            canonical = valid_map.get(rl) or aliases.get(rl) or r.strip()
            new_roles.append(canonical)
        unique_roles = list(dict.fromkeys(new_roles))
        is_modified = unique_roles != current_roles
        if "Top" in unique_roles and ("All Rounder" in unique_roles or "Finisher" in unique_roles):
            unique_roles.remove("Top")
            is_modified = True
            cleaned_top_count += 1
        if is_modified:
            p["roles"] = unique_roles
            await save_player(p)
            total_updated += 1
    await update.message.reply_text(
        f"✅ *Migration Complete*\n"
        f"Scanned: {len(players)}  Updated: {total_updated}  "
        f"Top removed: {cleaned_top_count}",
        parse_mode="Markdown"
    )


async def add_role_command(update, context):
    """/add_role Name Role"""
    if not await check_admin(update): return
    text = update.message.text.replace("/add_role", "").strip()
    if not text:
        await update.message.reply_text("Usage: `/add_role Name Role`", parse_mode="Markdown")
        return
    parts = text.rsplit(" ", 1)
    if len(parts) < 2:
        await update.message.reply_text("Usage: `/add_role Name Role`", parse_mode="Markdown")
        return
    name, role_input = parts[0].strip(), parts[1].strip()
    from config import POSITIONS_T20, POSITIONS_TEST
    valid_map = {r.lower(): r for r in POSITIONS_T20 + POSITIONS_TEST}
    aliases = {"hitting":"Top","batting":"Top","pace":"Pacer","spin":"Spinner",
               "all":"All Rounder","fielding":"Fielder","field":"Fielder",
               "defence":"Defence","def":"Defence","middle":"Middle",
               "wk":"WK","keeper":"WK","captain":"Captain","cap":"Captain","finisher":"Finisher","fin":"Finisher"}
    target_role = valid_map.get(role_input.lower()) or aliases.get(role_input.lower())
    if not target_role:
        await update.message.reply_text(f"❌ Unknown role: `{role_input}`", parse_mode="Markdown")
        return
    from database import get_player_by_name, save_player
    p = await get_player_by_name(name)
    if not p:
        await update.message.reply_text(f"❌ Player not found: {name}")
        return
    current = p.get("roles", [])
    if target_role in current:
        await update.message.reply_text(f"⚠️ Already has role *{target_role}*.", parse_mode="Markdown")
        return
    current.append(target_role)
    p["roles"] = current
    await save_player(p)
    await update.message.reply_text(f"✅ Added *{target_role}* to *{esc(p['name'])}*.", parse_mode="Markdown")


async def rem_role_command(update, context):
    """/rem_role Name Role"""
    if not await check_admin(update): return
    text = update.message.text.replace("/rem_role", "").strip()
    # Known roles — match from end of input to support multi-word roles like "All Rounder"
    KNOWN_ROLES = ["All Rounder", "Captain", "WK", "Top", "Middle", "Finisher", "Pacer", "Spinner", "Fielder"]
    role_input, name = None, None
    text_lower = text.lower()
    for role in sorted(KNOWN_ROLES, key=len, reverse=True):  # longest first
        if text_lower.endswith(role.lower()):
            role_input = role
            name = text[:len(text) - len(role)].strip()
            break
    if not role_input or not name:
        await update.message.reply_text("Usage: `/rem_role Name Role`\nRoles: Captain, WK, Top, Middle, All Rounder, Finisher, Pacer, Spinner, Fielder", parse_mode="Markdown")
        return
    from database import get_player_by_name, save_player
    p = await get_player_by_name(name)
    if not p:
        await update.message.reply_text(f"❌ Player not found: {name}")
        return
    current = p.get("roles", [])
    found = next((r for r in current if r.lower() == role_input.lower()), None)
    if not found:
        await update.message.reply_text(f"⚠️ Role `{role_input}` not found.", parse_mode="Markdown")
        return
    current.remove(found)
    p["roles"] = current
    await save_player(p)
    await update.message.reply_text(f"✅ Removed *{found}* from *{esc(p['name'])}*.", parse_mode="Markdown")


async def non_role_fix(update, context):
    """/nonrolefix — Sets unassigned role stats to 40-60 for all players."""
    if not await check_admin(update): return
    from database import get_all_players, save_player
    from config import ROLE_STATS_MAP
    import random
    players = await get_all_players()
    updated = 0
    for p in players:
        roles_lower = [r.lower() for r in p.get("roles", [])]
        stats = p.get("stats", {})
        changed = False
        for role_name, stat_key in ROLE_STATS_MAP.items():
            if role_name.lower() in roles_lower:
                continue
            val = random.randint(40, 60)
            for mode in ["ipl", "odi", "test"]:
                if mode not in stats: stats[mode] = {}
                stats[mode][stat_key] = val
                changed = True
        if changed:
            p["stats"] = stats
            await save_player(p)
            updated += 1
    await update.message.reply_text(
        f"✅ Non-role fix done. Updated {updated}/{len(players)} players."
    )


async def run_fix_now_command(update, context):
    """/run_fix_now — Runs the stat fix script."""
    if not await check_admin(update): return
    await update.message.reply_text("🔄 Running stat fix...")
    from io import StringIO
    import sys as _sys
    try:
        from run_fix_now import run_fix_directly
        old = _sys.stdout
        _sys.stdout = buf = StringIO()
        run_fix_directly()
        _sys.stdout = old
        out = buf.getvalue()
        summary = "\n".join([l for l in out.split("\n") if any(k in l for k in ["Processed","Updated","DONE","Backup"])])
        await update.message.reply_text(f"✅ Done.\n{summary or 'Completed.'}")
    except Exception as e:
        await update.message.reply_text(f"❌ Error: {e}")


async def revert_command(update, context):
    """/revert — Reverts stats from backup."""
    if not await check_admin(update): return
    try:
        from run_fix_now import revert_stats
        success, msg = revert_stats()
        await update.message.reply_text(f"{'✅' if success else '❌'} {msg}")
    except Exception as e:
        await update.message.reply_text(f"❌ {e}")


# ═══════════════════════════════════════════════════════════════════
# IPL SPECIFIC COMMANDS
# ═══════════════════════════════════════════════════════════════════

async def add_player_ipl(update, context):
    """/add_playeripl name=X roles=A,B image=URL"""
    if not await check_admin(update): return
    import re
    text = re.sub(r"^/add_playeripl(@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    if not re.match(r"^(name|roles|image)\s*=", text, re.IGNORECASE):
        text = "name=" + text
    text += " "
    pattern = r"(name|roles|image)\s*=\s*(.*?)(?=\s+(?:name|roles|image)\s*=|$) "[:-1]
    parsed = {m.group(1).lower(): m.group(2).strip()
              for m in re.finditer(pattern, text, re.IGNORECASE | re.DOTALL)}
    if not all(k in parsed for k in ["name", "roles", "image"]):
        await update.message.reply_text("Usage: /add_playeripl name=X roles=A,B image=URL")
        return
    name, image_url = parsed["name"], parsed["image"]
    from config import POSITIONS_T20
    valid_map = {r.lower(): r for r in POSITIONS_T20}
    aliases = {
        "hitting": "Top", "keeper": "WK", "cap": "Captain",
        "pace": "Pacer", "spin": "Spinner", "all": "All Rounder",
        "ar": "All Rounder", "allrounder": "All Rounder", "all-rounder": "All Rounder",
        "mid": "Middle", "fin": "Finisher", "field": "Fielder",
    }
    final_roles = [valid_map.get(r.strip().lower(), aliases.get(r.strip().lower(), r.strip()))
                   for r in parsed["roles"].split(",") if r.strip()]
    from database import save_player
    p, pid = await _resolve_or_make_player_id(name, "PL_", "cricket")
    if not p:
        p = {"player_id": pid, "name": name, "sport": "cricket", "roles": [], "image_file_id": None,
             "ipl_roles": final_roles, "ipl_image_file_id": None, "ipl_image_url": image_url,
             "image_url": image_url, "stats": {"ipl": {}}}
    else:
        p.setdefault("sport", "cricket")
        p["ipl_roles"] = final_roles
        p["ipl_image_url"] = image_url
        if not p.get("image_url"):
            p["image_url"] = image_url
        p.setdefault("stats", {}).setdefault("ipl", {})
    msg = await context.bot.send_photo(chat_id=update.effective_chat.id, photo=image_url, caption=f"IPL: {name}")
    p["ipl_image_file_id"] = msg.photo[-1].file_id
    if not p.get("image_file_id"):
        p["image_file_id"] = p["ipl_image_file_id"]
    await save_player(p)
    await update.message.reply_text(f"✅ IPL data updated for *{esc(p['name'])}*", parse_mode="Markdown")


async def add_role_ipl(update, context):
    if not await check_admin(update): return
    import re
    text = re.sub(r"^/add_roleipl(@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    from config import POSITIONS_T20
    valid_map = {r.lower(): r for r in POSITIONS_T20}
    aliases = {
        "hitting": "Top", "keeper": "WK", "cap": "Captain",
        "pace": "Pacer", "spin": "Spinner", "all": "All Rounder",
        "ar": "All Rounder", "allrounder": "All Rounder", "all-rounder": "All Rounder",
        "mid": "Middle", "fin": "Finisher", "field": "Fielder",
    }
    candidates = sorted(set(list(valid_map.keys()) + list(aliases.keys())), key=len, reverse=True)
    role_input, name = None, None
    text_lower = text.lower()
    for key in candidates:
        if text_lower.endswith(key) and (len(text_lower) == len(key) or text_lower[len(text_lower) - len(key) - 1].isspace()):
            role_input = key
            name = text[:len(text) - len(key)].strip()
            break
    if not role_input or not name:
        await update.message.reply_text("Usage: /add_roleipl Name Role\nRoles: Captain, WK, Top, Middle, All Rounder, Finisher, Pacer, Spinner, Fielder")
        return
    target = valid_map.get(role_input, aliases.get(role_input, role_input))
    from database import get_player_by_name_and_sport, save_player
    p = await get_player_by_name_and_sport(name, "cricket")
    if not p:
        await update.message.reply_text("Player not found.")
        return
    current = p.get("ipl_roles", [])
    if target not in current:
        current.append(target)
        p["ipl_roles"] = current
        await save_player(p)
        await update.message.reply_text(f"✅ Added {target} to {p['name']} (IPL).")
    else:
        await update.message.reply_text(f"⚠️ Already has {target} in IPL.")


async def rem_role_ipl(update, context):
    if not await check_admin(update): return
    import re
    text = re.sub(r"^/rem_roleipl(@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    # Known roles — match from end of input to support multi-word roles like "All Rounder"
    KNOWN_ROLES = ["All Rounder", "Captain", "WK", "Top", "Middle", "Finisher", "Pacer", "Spinner", "Fielder"]
    role_input, name = None, None
    text_lower = text.lower()
    for role in sorted(KNOWN_ROLES, key=len, reverse=True):  # longest first
        if text_lower.endswith(role.lower()):
            role_input = role
            name = text[:len(text) - len(role)].strip()
            break
    if not role_input or not name:
        await update.message.reply_text("Usage: /rem_roleipl Name Role\nRoles: Captain, WK, Top, Middle, All Rounder, Finisher, Pacer, Spinner, Fielder")
        return
    from database import get_player_by_name_and_sport, save_player
    p = await get_player_by_name_and_sport(name, "cricket")
    if not p:
        await update.message.reply_text("Player not found.")
        return
    current = p.get("ipl_roles", [])
    found = next((r for r in current if r.lower() == role_input.lower()), None)
    if found:
        current.remove(found)
        p["ipl_roles"] = current
        await save_player(p)
        await update.message.reply_text(f"✅ Removed {found} from {p['name']} (IPL).")
    else:
        await update.message.reply_text(f"⚠️ Role {role_input} not found for {name} (IPL).")


async def add_role_test(update, context):
    if not await check_admin(update): return
    import re
    msg = getattr(update, 'effective_message', None) or getattr(update, 'message', None)
    if not msg or not msg.text: return
    text = re.sub(r"^/add_roletest(@\w+)?\s*", "", msg.text, flags=re.IGNORECASE).strip()
    KNOWN_ROLES = ["All Rounder", "Captain", "WK", "Top", "Middle", "Defence", "Pacer", "Spinner", "Fielder"]
    role_input, name = None, None
    text_lower = text.lower()
    for role in sorted(KNOWN_ROLES, key=len, reverse=True):
        if text_lower.endswith(role.lower()):
            role_input = role
            name = text[:len(text) - len(role)].strip()
            break
    if not role_input or not name:
        await update.message.reply_text("Usage: /add_roletest Name Role\nRoles: Captain, WK, Top, Middle, Defence, All Rounder, Pacer, Spinner, Fielder")
        return
    from database import get_player_by_name_and_sport, save_player
    p = await get_player_by_name_and_sport(name, "cricket")
    if not p:
        await update.message.reply_text("Player not found.")
        return
    current = p.get("test_roles", [])
    if role_input in current:
        await update.message.reply_text(f"Already has {role_input}.")
        return
    current.append(role_input)
    p["test_roles"] = current
    await save_player(p)
    await update.message.reply_text(f"✅ Added {role_input} to {p['name']} (Test).")


async def rem_role_test(update, context):
    if not await check_admin(update): return
    import re
    text = re.sub(r"^/rem_roletest(@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    KNOWN_ROLES = ["All Rounder", "Captain", "WK", "Top", "Middle", "Defence", "Pacer", "Spinner", "Fielder", "Finisher"]
    role_input, name = None, None
    text_lower = text.lower()
    for role in sorted(KNOWN_ROLES, key=len, reverse=True):
        if text_lower.endswith(role.lower()):
            role_input = role
            name = text[:len(text) - len(role)].strip()
            break
    if not role_input or not name:
        await update.message.reply_text("Usage: /rem_roletest Name Role\nRoles: Captain, WK, Top, Middle, Defence, All Rounder, Pacer, Spinner, Fielder")
        return
    from database import get_player_by_name_and_sport, save_player
    p = await get_player_by_name_and_sport(name, "cricket")
    if not p:
        await update.message.reply_text("Player not found.")
        return
    current = p.get("test_roles", [])
    found = next((r for r in current if r.lower() == role_input.lower()), None)
    if found:
        current.remove(found)
        p["test_roles"] = current
        await save_player(p)
        await update.message.reply_text(f"✅ Removed {found} from {p['name']} (Test).")
    else:
        await update.message.reply_text(f"⚠️ Role {role_input} not found for {p['name']} (Test).")


async def rem_player_odi(update, context):
    """/rem_playerodi Name — removes ODI stats from a player"""
    if not await check_admin(update): return
    name = update.message.text.replace("/rem_playerodi", "").strip()
    if not name:
        await update.message.reply_text("Usage: /rem_playerodi Player Name")
        return
    from database import get_player_by_name_and_sport, get_player_by_name, save_player
    p = await get_player_by_name_and_sport(name, "cricket")
    if not p:
        p_fallback = await get_player_by_name(name)
        if p_fallback and p_fallback.get("sport") in ("cricket", None):
            p = p_fallback
    if not p:
        await update.message.reply_text(f"Cricket player not found: {name}")
        return
    stats = p.get("stats", {})
    if "odi" not in stats:
        await update.message.reply_text(f"{p['name']} has no ODI stats.")
        return
    del stats["odi"]
    p["stats"] = stats
    await save_player(p)
    await update.message.reply_text(f"✅ ODI stats removed from {p['name']}. They are no longer in ODI pool.")


async def rem_player_test(update, context):
    """/rem_playertest Name — removes Test stats from a player"""
    if not await check_admin(update): return
    name = update.message.text.replace("/rem_playertest", "").strip()
    if not name:
        await update.message.reply_text("Usage: /rem_playertest Player Name")
        return
    from database import get_player_by_name_and_sport, get_player_by_name, save_player
    p = await get_player_by_name_and_sport(name, "cricket")
    if not p:
        p_fallback = await get_player_by_name(name)
        if p_fallback and p_fallback.get("sport") in ("cricket", None):
            p = p_fallback
    if not p:
        await update.message.reply_text(f"Cricket player not found: {name}")
        return
    stats = p.get("stats", {})
    if "test" not in stats:
        await update.message.reply_text(f"{p['name']} has no Test stats.")
        return
    del stats["test"]
    p["stats"] = stats
    p["test_roles"] = []
    await save_player(p)
    await update.message.reply_text(f"✅ Test stats removed from {p['name']}. They are no longer in Test pool.")


async def add_player_test(update, context):
    """/add_playertest name=X roles=A,B image=URL
    
    Adds or updates a player's Test mode entry.
    Roles: Captain, WK, Top, Middle, Defence, All Rounder, Pacer, Spinner, Fielder
    Use /setstats name=X format=test ... to set stats separately.
    """
    if not await check_admin(update): return
    import re
    text = re.sub(r"^/add_playertest(@\w+)?\s*", "", update.message.text or "", flags=re.IGNORECASE).strip()
    # Allow bare name if no key= prefix given
    if not re.match(r"^(name|roles|image)\s*=", text, re.IGNORECASE):
        text = "name=" + text
    text += " "
    pattern = r"(name|roles|image)\s*=\s*(.*?)(?=\s+(?:name|roles|image)\s*=|$) "[:-1]
    parsed = {m.group(1).lower(): m.group(2).strip()
              for m in re.finditer(pattern, text, re.IGNORECASE | re.DOTALL)}
    if "name" not in parsed or not parsed["name"]:
        await update.message.reply_text(
            "Usage: /add_playertest name=X roles=A,B image=URL\n"
            "Roles: Captain, WK, Top, Middle, Defence, All Rounder, Pacer, Spinner, Fielder"
        )
        return
    name = parsed["name"]
    image_url = parsed.get("image", "")

    # Parse roles — same valid set as Test positions
    VALID_TEST_ROLES = {"Captain", "WK", "Top", "Middle", "Defence", "All Rounder", "Pacer", "Spinner", "Fielder"}
    role_aliases = {
        "cap": "Captain", "keeper": "WK", "wk": "WK", "ar": "All Rounder",
        "all": "All Rounder", "allrounder": "All Rounder", "all-rounder": "All Rounder",
        "pace": "Pacer", "spin": "Spinner",
        "def": "Defence", "defence": "Defence", "field": "Fielder", "mid": "Middle",
    }
    valid_map = {r.lower(): r for r in VALID_TEST_ROLES}
    raw_roles = [r.strip() for r in parsed.get("roles", "").split(",") if r.strip()]
    final_roles = [valid_map.get(r.lower(), role_aliases.get(r.lower(), r)) for r in raw_roles]
    final_roles = [r for r in final_roles if r in VALID_TEST_ROLES]

    from database import save_player
    p, new_pid = await _resolve_or_make_player_id(name, "TEST_", "cricket")
    if not p:
        p = {
            "player_id": new_pid,
            "name": name, "sport": "cricket",
            "roles": [], "ipl_roles": [], "test_roles": [],
            "stats": {}
        }
    p.setdefault("sport", "cricket")
    p.setdefault("stats", {})
    p.setdefault("test_roles", [])
    if final_roles:
        p["test_roles"] = final_roles
    if image_url:
        p["test_image_url"] = image_url
    if "test" not in p["stats"]:
        # Placeholder stats — admin must run /setstats to fill in values
        p["stats"]["test"] = {
            "leadership": 0, "wicket_keeping": 0, "batting_power": 0,
            "batting_control": 0, "batting_defence": 0, "all_round": 0,
            "bowling_pace": 0, "bowling_spin": 0, "fielding": 0
        }
    await save_player(p)
    roles_txt = esc(", ".join(p.get("test_roles", [])) if p.get("test_roles") else "None (use /add_roletest to add)")
    await update.message.reply_text(
        f"✅ Test player *{esc(name)}* added/updated.\nRoles: {roles_txt}\n"
        f"Use `/setstats {esc(name)} format=test cap=80 ...` to set stats.",
        parse_mode="Markdown"
    )




async def update_image_command(update, context):
    """/update_image Name [format=ipl|odi|test|pkl] URL"""
    if not await check_admin(update): return
    import re

    msg = update.effective_message or (update.callback_query.message if update.callback_query else None)
    if not msg:
        return

    raw_text = msg.caption or msg.text or ""
    text = re.sub(r'^/update_image(@\w+)?\s*', '', raw_text, flags=re.IGNORECASE).strip()

    photo_fid = None
    url = None
    if msg.photo:
        photo_fid = msg.photo[-1].file_id
        rest = text
    else:
        parts = text.rsplit(" ", 1)
        if len(parts) < 2 or not parts[1].strip().lower().startswith(("http://", "https://")):
            await msg.reply_text("Usage: /update_image Name [format=ipl|odi|test|fifa|wwe|pkl] URL (or attach photo with caption)")
            return
        rest, url = parts[0].strip(), parts[1].strip()

    # Match format
    fmt_m = re.search(r"format=(ipl|odi|test|fifa|wwe|pkl|kabaddi)", rest, re.IGNORECASE)
    if fmt_m:
        target_format = fmt_m.group(1).lower()
        if target_format == "kabaddi":
            target_format = "pkl"
        name = re.sub(r"format=(ipl|odi|test|fifa|wwe|pkl|kabaddi)", "", rest, flags=re.IGNORECASE).strip()
    else:
        last_word_match = re.search(r"\s+(ipl|odi|test|fifa|wwe|pkl|kabaddi)$", rest, re.IGNORECASE)
        if last_word_match:
            target_format = last_word_match.group(1).lower()
            if target_format == "kabaddi":
                target_format = "pkl"
            name = rest[:last_word_match.start()].strip()
        else:
            target_format = "odi"
            name = rest

    if not name:
        await msg.reply_text("Usage: /update_image Name [format=ipl|odi|test|fifa|wwe|pkl] URL")
        return

    sport_map = {
        "ipl": "cricket", "odi": "cricket", "test": "cricket",
        "fifa": "football", "wwe": "wwe", "pkl": "kabaddi"
    }
    target_sport = sport_map.get(target_format, "cricket")

    p = await _resolve_player_or_prompt(
        msg,
        update.effective_user.id,
        name,
        target_sport,
        {"type": "update_image", "format": target_format, "url": url, "photo_fid": photo_fid},
        action_label=f"update their {target_format.upper()} image",
        not_found_msg=f"❌ Player not found in sport '{target_sport}': {name}",
    )
    if not p:
        return

    _, resp_text, use_md = await _apply_image_update(
        context.bot, update.effective_chat.id, p, target_format, url=url, photo_fid=photo_fid
    )
    await msg.reply_text(resp_text, parse_mode="Markdown" if use_md else None)




async def enable_ipl_command(update, context):
    from database import get_db
    get_db().system_config.update_one({"key": "ipl_mode"}, {"$set": {"enabled": True}}, upsert=True)
    await update.message.reply_text("✅ IPL Mode ENABLED.")


async def disable_ipl_command(update, context):
    from database import get_db
    get_db().system_config.update_one({"key": "ipl_mode"}, {"$set": {"enabled": False}}, upsert=True)
    await update.message.reply_text("⛔ IPL Mode DISABLED.")


async def player_list_ipl(update, context):
    """/playerlist_ipl — Paginated IPL player list."""
    if not await check_admin(update): return
    from database import get_all_players
    players = await get_all_players()
    ipl = [p for p in players if p.get("ipl_roles")]
    if not ipl:
        await update.message.reply_text("No IPL players found.")
        return
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    lines = [f"🏆 *IPL Pool* ({len(ipl)} players)"]
    for p in ipl[:30]:
        roles = ", ".join(p.get("ipl_roles", [])[:2])
        lines.append(f"• {esc(p['name'])} — {roles}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ═══════════════════════════════════════════════════════════════════
# BANNER & BROADCAST
# ═══════════════════════════════════════════════════════════════════

async def handle_banner(update, context):
    """/banner <mode> <url>  (mode: ipl|odi|test|fifa|wwe|pkl|all)"""
    if not await check_admin(update): return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text(
            "Usage: `/banner <mode> <url>`\nModes: ipl · odi · test · fifa · wwe · pkl · all",
            parse_mode="Markdown"
        )
        return
    mode, url = args[0].lower(), args[1].strip()
    if mode == "kabaddi":
        mode = "pkl"
    valid_modes = {"ipl", "odi", "test", "fifa", "wwe", "pkl", "all"}
    if mode not in valid_modes:
        await update.message.reply_text(f"❌ Invalid mode `{mode}`. Valid modes: ipl, odi, test, fifa, wwe, pkl, all", parse_mode="Markdown")
        return
    from database import set_banner
    if mode == "all":
        for m in ("ipl", "odi", "test", "fifa", "wwe", "pkl"):
            await set_banner(m, url)
        await update.message.reply_text(f"✅ All banners updated!", parse_mode="Markdown")
    else:
        await set_banner(mode, url)
        await update.message.reply_text(f"✅ `{mode.upper()}` banner updated!", parse_mode="Markdown")


async def get_current_banner(mode: str) -> str:
    from database import get_banner
    from config import DRAFT_BANNER_IPL, DRAFT_BANNER_ODI, DRAFT_BANNER_TEST, DRAFT_BANNER_FIFA, DRAFT_BANNER_WWE, DRAFT_BANNER_PKL
    defaults = {
        "ipl": DRAFT_BANNER_IPL,
        "odi": DRAFT_BANNER_ODI,
        "test": DRAFT_BANNER_TEST,
        "intl": DRAFT_BANNER_ODI,
        "fifa": DRAFT_BANNER_FIFA,
        "wwe": DRAFT_BANNER_WWE,
        "pkl": DRAFT_BANNER_PKL,
        "kabaddi": DRAFT_BANNER_PKL,
    }
    override = await get_banner(mode)
    return override if override else defaults.get(mode, DRAFT_BANNER_ODI)


_BROADCAST_ACTIVE = False
_PENDING_BROADCASTS: dict = {}  # bc_id -> {text, admin_id, created_at, total_chats}

async def handle_broadcast(update, context):
    """/broadcast message — shows preview and requires confirmation. Supports optional image URL banner via href."""
    if not await check_admin(update): return
    global _BROADCAST_ACTIVE
    msg_obj = update.effective_message
    if not msg_obj:
        return

    if _BROADCAST_ACTIVE:
        await msg_obj.reply_text("⚠️ A broadcast is currently in progress. Please wait for it to finish.")
        return

    raw_input = (msg_obj.text or msg_obj.caption or "").strip()
    msg = ""
    for prefix in ("/broadcast", "/bc"):
        if raw_input.startswith(prefix):
            msg = raw_input[len(prefix):].strip()
            break

    # Extract image URL if provided as first token or image=...
    image_url = None
    raw_text = msg
    first_token = msg.split()[0] if msg.split() else ""
    if first_token.lower().startswith("image=") or first_token.lower().startswith("img="):
        image_url = first_token.split("=", 1)[1].strip()
        raw_text = msg[len(first_token):].strip()
    elif first_token.startswith("http://") or first_token.startswith("https://"):
        image_url = first_token
        raw_text = msg[len(first_token):].strip()

    # Also check if replying to a message with a URL
    if not image_url and msg_obj.reply_to_message:
        reply_txt = (msg_obj.reply_to_message.text or msg_obj.reply_to_message.caption or "").strip()
        if reply_txt.startswith("http://") or reply_txt.startswith("https://"):
            image_url = reply_txt.split()[0]

    if not raw_text and not image_url:
        await msg_obj.reply_text(
            "📢 <b>Broadcast Usage:</b>\n\n"
            "• Text only:\n<code>/broadcast Your message here</code>\n\n"
            "• With image banner (href preview):\n<code>/broadcast https://example.com/banner.jpg Your message here</code>\n"
            "or: <code>/broadcast img=https://example.com/banner.jpg Your message here</code>",
            parse_mode="HTML"
        )
        return

    from database import get_all_chats
    chats = await get_all_chats()
    if not chats:
        await msg_obj.reply_text("❌ No active chats found.")
        return

    import uuid, re
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    bc_id = f"bc_{uuid.uuid4().hex[:8]}"
    _PENDING_BROADCASTS[bc_id] = {
        "text": raw_text,
        "image_url": image_url,
        "admin_id": update.effective_user.id,
        "created_at": time.time(),
        "total_chats": len(chats)
    }

    # Clean up old pending broadcasts (> 15 min old)
    cutoff = time.time() - 900
    for k in list(_PENDING_BROADCASTS.keys()):
        if _PENDING_BROADCASTS[k]["created_at"] < cutoff:
            _PENDING_BROADCASTS.pop(k, None)

    html_preview = re.sub(r"\*\*(.*?)\*\*", r"<b>\1</b>", raw_text) if raw_text else "<i>(Image banner only)</i>"
    href_tag = f'<a href="{image_url}">&#8205;</a>' if image_url else ""
    img_line = f"🖼️ <b>Image Banner:</b> Included (href preview)\n" if image_url else ""
    preview_box = (
        f"{href_tag}"
        f"📢 <b>Broadcast Preview</b>\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"{html_preview}\n"
        f"━━━━━━━━━━━━━━━━━━\n\n"
        f"{img_line}"
        f"🎯 <b>Target:</b> {len(chats)} active chats\n\n"
        f"Are you sure you want to broadcast this message?"
    )

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Confirm Send", callback_data=f"bc_ok|{bc_id}"),
        InlineKeyboardButton("❌ Cancel",       callback_data=f"bc_no|{bc_id}")
    ]])

    await msg_obj.reply_text(preview_box, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=False)


async def handle_broadcast_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles ✅ Confirm and ❌ Cancel for broadcasts with concurrency & permission lock."""
    query = update.callback_query
    data = query.data or ""
    parts = data.split("|")
    action = parts[0]
    bc_id = parts[1] if len(parts) > 1 else ""

    global _BROADCAST_ACTIVE
    bc_data = _PENDING_BROADCASTS.get(bc_id)

    if not bc_data:
        try:
            await query.answer("❌ Broadcast request expired or not found.", show_alert=True)
            await query.edit_message_text("❌ Broadcast request expired.")
        except Exception:
            pass
        return

    if query.from_user.id != bc_data["admin_id"]:
        from utils.rate_limit import safe_answer_unauthorized
        await safe_answer_unauthorized(query, "⛔ Only the admin who initiated this broadcast can confirm it.")
        return

    if action == "bc_no":
        _PENDING_BROADCASTS.pop(bc_id, None)
        try:
            await query.answer("Broadcast cancelled.")
            await query.edit_message_text("❌ <b>Broadcast cancelled.</b>", parse_mode="HTML")
        except Exception:
            pass
        return

    if action == "bc_ok":
        if _BROADCAST_ACTIVE:
            try:
                await query.answer("⚠️ Another broadcast is currently running!", show_alert=True)
            except Exception:
                pass
            return

        _BROADCAST_ACTIVE = True
        _PENDING_BROADCASTS.pop(bc_id, None)

        try:
            await query.answer("Starting broadcast...")
        except Exception:
            pass

        from database import get_all_chats, get_db
        chats = await get_all_chats()
        msg_text = bc_data.get("text", "")
        image_url = bc_data.get("image_url")

        try:
            await query.edit_message_text(f"📢 <b>Broadcasting to {len(chats)} chats...</b>", parse_mode="HTML")
        except Exception:
            pass

        import asyncio, re
        from telegram.error import Forbidden

        async def _run_broadcast():
            global _BROADCAST_ACTIVE
            success = failed = 0
            html = re.sub(r"\*\*(.*?)\*\*", r"<b>\1</b>", msg_text) if msg_text else ""
            href_tag = f'<a href="{image_url}">&#8205;</a>' if image_url else ""
            if html:
                text_out = f"{href_tag}📢 <b>Announcement</b>\n\n{html}"
            else:
                text_out = f"{href_tag}📢 <b>Announcement</b>"
            try:
                for chat_id in chats:
                    try:
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=text_out,
                            parse_mode="HTML",
                            disable_web_page_preview=False
                        )
                        success += 1
                        await asyncio.sleep(0.5)
                    except Forbidden:
                        await get_db().chats.delete_one({"chat_id": chat_id})
                        failed += 1
                    except Exception as e:
                        err_str = str(e).lower()
                        if any(x in err_str for x in ("chat not found", "not enough rights", "chat_restricted")):
                            try:
                                await get_db().chats.delete_one({"chat_id": chat_id})
                            except Exception:
                                pass
                        elif "migrated to supergroup" in err_str:
                            m = re.search(r"-100\d+", str(e))
                            if m:
                                try:
                                    new_id = int(m.group(0))
                                    await get_db().chats.delete_one({"chat_id": chat_id})
                                    await get_db().chats.update_one({"chat_id": new_id}, {"$set": {"chat_id": new_id}}, upsert=True)
                                    await context.bot.send_message(
                                        chat_id=new_id,
                                        text=text_out,
                                        parse_mode="HTML",
                                        disable_web_page_preview=False
                                    )
                                    success += 1
                                    await asyncio.sleep(0.5)
                                    continue
                                except Exception:
                                    pass
                        logger.warning(f"Broadcast fail {chat_id}: {e}")
                        failed += 1
                try:
                    await query.edit_message_text(
                        f"✅ <b>Broadcast Complete!</b>\nSent: {success} ✅  Failed: {failed} ❌",
                        parse_mode="HTML"
                    )
                except Exception:
                    pass
            finally:
                _BROADCAST_ACTIVE = False

        asyncio.create_task(_run_broadcast())


# ═══════════════════════════════════════════════════════════════════
# FIFA IMAGE / REMOVE
# ═══════════════════════════════════════════════════════════════════

async def update_image_fifa(update, context):
    """/update_imagefifa Name URL"""
    if not await check_admin(update): return
    import re
    msg = update.effective_message
    if not msg:
        return
    raw_text = msg.caption or msg.text or ""
    text = re.sub(r'^/update_imagefifa(@\w+)?\s*', '', raw_text, flags=re.IGNORECASE).strip()

    photo_fid = None
    url = None
    if msg.photo:
        photo_fid = msg.photo[-1].file_id
        name = text
    else:
        parts = text.split()
        if parts and parts[-1].startswith("http"):
            url = parts[-1]
            name = " ".join(parts[:-1]).strip()
        else:
            await msg.reply_text("Usage: /update_imagefifa Name URL (or attach photo with caption)")
            return

    if not name:
        await msg.reply_text("Usage: /update_imagefifa Name URL (or attach photo with caption)")
        return

    p = await _resolve_player_or_prompt(
        msg,
        update.effective_user.id,
        name,
        "football",
        {"type": "update_image", "format": "fifa", "url": url, "photo_fid": photo_fid},
        action_label="update their FIFA image",
        not_found_msg=f"❌ FIFA player not found: {name}",
    )
    if not p:
        return

    _, resp_text, use_md = await _apply_image_update(
        context.bot, update.effective_chat.id, p, "fifa", url=url, photo_fid=photo_fid
    )
    await msg.reply_text(resp_text, parse_mode="Markdown" if use_md else None)



async def remove_player_fifa(update, context):
    """/removeplayerfifa Name or ID"""
    if not await check_admin(update): return
    text = update.message.text.replace("/removeplayerfifa", "").strip()
    if not text:
        await update.message.reply_text("Usage: /removeplayerfifa Name")
        return
    from database import get_player, get_player_by_name_and_sport, get_db, clear_player_cache
    p = None
    if text.startswith("fifa_") or text.startswith("PL_"):
        p = await get_player(text)
    if not p:
        p = await get_player_by_name_and_sport(text, "football")
    if not p or p.get("sport") != "football":
        await update.message.reply_text(f"❌ FIFA player '{text}' not found in football pool.")
        return
    db = get_db()
    await db.players.delete_one({"player_id": p["player_id"]})
    clear_player_cache()
    from database import _invalidate_card_pool_cache
    _invalidate_card_pool_cache()
    await update.message.reply_text(f"✅ Removed FIFA player *{esc(p['name'])}* (`{p['player_id']}`).", parse_mode="Markdown")


# ── /update_card ─────────────────────────────────────────────────────────────
async def handle_update_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/update_card <name> format=<fmt> ovr=<n> rarity=<tier> — Admin only."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text(
            "Usage: /update_card <name> format=<ipl|odi|test|wwe|fifa|pkl> ovr=<number> rarity=<common|rare|epic|legend>"
        )
        return
    # Parse kwargs from args
    params = {}
    name_parts = []
    for a in args:
        if '=' in a:
            k, v = a.split('=', 1)
            params[k.lower()] = v.strip()
        else:
            name_parts.append(a)
    name_query = ' '.join(name_parts)
    fmt    = params.get('format', '').lower()
    ovr_s  = params.get('ovr', '')
    rarity = params.get('rarity', '').lower()
    if not all([name_query, fmt, ovr_s, rarity]):
        await update.effective_message.reply_text("❌ Missing required parameters. Provide name, format, ovr, and rarity.")
        return
    if fmt not in ('ipl', 'odi', 'test', 'wwe', 'fifa', 'pkl'):
        await update.effective_message.reply_text("❌ Invalid format. Use: ipl, odi, test, wwe, fifa, pkl")
        return
    if rarity not in ('common', 'rare', 'epic', 'legend'):
        await update.effective_message.reply_text("❌ Invalid rarity. Use: common, rare, epic, legend")
        return
    try:
        ovr = int(ovr_s)
    except ValueError:
        await update.effective_message.reply_text("❌ OVR must be a number.")
        return
    from database import get_db, update_card_catalog, _invalidate_card_pool_cache
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    import re
    db = get_db()
    target_pid = params.get('id') or params.get('player_id')
    if target_pid:
        player = await db.players.find_one({"player_id": target_pid})
        if not player:
            await update.effective_message.reply_text(f"❌ Player ID `{target_pid}` not found.", parse_mode='Markdown')
            return
    else:
        pattern = re.compile(re.escape(name_query), re.IGNORECASE)
        players = await db.players.find({"name": pattern}).to_list(10)
        if not players:
            await update.effective_message.reply_text(f"❌ No player found matching '{name_query}'.")
            return
        exact = [p for p in players if p.get('name', '').strip().lower() == name_query.strip().lower()]
        target_candidates = exact if exact else players
        has_card = [p for p in target_candidates if fmt in p.get('cards', {})]
        if len(has_card) == 1:
            player = has_card[0]
        elif len(exact) == 1:
            player = exact[0]
        elif len(players) == 1:
            player = players[0]
        else:
            buttons = [
                [InlineKeyboardButton(f"• {p['name']} ({p.get('player_id', '')})", callback_data=f"adm_card|upd|{p['player_id']}|{fmt}|{ovr}|{rarity}")]
                for p in players[:8]
            ]
            await update.effective_message.reply_text(
                f"Multiple players found for *{name_query}*. Tap to update card:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode='Markdown'
            )
            return

    success = await update_card_catalog(player['player_id'], fmt, ovr, rarity)
    _invalidate_card_pool_cache()
    if not success:
        await update.effective_message.reply_text(
            f"❌ '{player['name']}' has no {fmt.upper()} card in catalog yet.\nUse /add_card first."
        )
        return
    RARITY_EMOJI = {'common': '⚪', 'rare': '🔵', 'epic': '🟣', 'legend': '🟡'}
    await update.effective_message.reply_text(
        f"✅ Updated card:\n*{player['name']}* ({fmt.upper()})\n"
        f"OVR: {ovr} | {RARITY_EMOJI[rarity]} {rarity.title()}",
        parse_mode='Markdown'
    )

# ── /add_card ─────────────────────────────────────────────────────────────────
async def handle_add_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/add_card <name> format=<fmt> ovr=<n> rarity=<tier> — Admin only."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text(
            "Usage: /add_card <name> format=<ipl|odi|test|wwe|fifa|pkl> ovr=<number> rarity=<common|rare|epic|legend>"
        )
        return
    params = {}
    name_parts = []
    for a in args:
        if '=' in a:
            k, v = a.split('=', 1)
            params[k.lower()] = v.strip()
        else:
            name_parts.append(a)
    name_query = ' '.join(name_parts)
    fmt    = params.get('format', '').lower()
    ovr_s  = params.get('ovr', '')
    rarity = params.get('rarity', '').lower()
    if not all([name_query, fmt, ovr_s, rarity]):
        await update.effective_message.reply_text("❌ Missing required parameters.")
        return
    if fmt not in ('ipl', 'odi', 'test', 'wwe', 'fifa', 'pkl'):
        await update.effective_message.reply_text("❌ Invalid format. Use: ipl, odi, test, wwe, fifa, pkl")
        return
    if rarity not in ('common', 'rare', 'epic', 'legend'):
        await update.effective_message.reply_text("❌ Invalid rarity. Use: common, rare, epic, legend")
        return
    try:
        ovr = int(ovr_s)
    except ValueError:
        await update.effective_message.reply_text("❌ OVR must be a number.")
        return
    from database import get_db, add_to_card_catalog, _invalidate_card_pool_cache
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    import re
    db = get_db()
    target_pid = params.get('id') or params.get('player_id')
    if target_pid:
        player = await db.players.find_one({"player_id": target_pid})
        if not player:
            await update.effective_message.reply_text(f"❌ Player ID `{target_pid}` not found.", parse_mode='Markdown')
            return
    else:
        pattern = re.compile(re.escape(name_query), re.IGNORECASE)
        players = await db.players.find({"name": pattern}).to_list(10)
        if not players:
            await update.effective_message.reply_text(f"❌ No player found matching '{name_query}'.")
            return
        exact = [p for p in players if p.get('name', '').strip().lower() == name_query.strip().lower()]
        target_candidates = exact if exact else players
        sport_target = "football" if fmt == "fifa" else "wwe" if fmt == "wwe" else "kabaddi" if fmt == "pkl" else "cricket"
        sport_matched = [p for p in target_candidates if (p.get('sport') == sport_target or (sport_target == 'cricket' and p.get('sport') in (None, 'cricket')))]
        if len(sport_matched) == 1:
            player = sport_matched[0]
        elif len(exact) == 1:
            player = exact[0]
        elif len(players) == 1:
            player = players[0]
        else:
            buttons = [
                [InlineKeyboardButton(f"• {p['name']} ({p.get('player_id', '')})", callback_data=f"adm_card|add|{p['player_id']}|{fmt}|{ovr}|{rarity}")]
                for p in players[:8]
            ]
            await update.effective_message.reply_text(
                f"Multiple players found for *{name_query}*. Tap to add card:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode='Markdown'
            )
            return

    success = await add_to_card_catalog(player['player_id'], fmt, ovr, rarity)
    _invalidate_card_pool_cache()
    RARITY_EMOJI = {'common': '⚪', 'rare': '🔵', 'epic': '🟣', 'legend': '🟡'}
    if not success:
        await update.effective_message.reply_text(
            f"❌ *{player['name']}* already has an {fmt.upper()} card in the catalog.",
            parse_mode='Markdown'
        )
        return
    await update.effective_message.reply_text(
        f"✅ Added to card catalog:\n*{player['name']}* ({fmt.upper()})\n"
        f"OVR: {ovr} | {RARITY_EMOJI[rarity]} {rarity.title()}",
        parse_mode='Markdown'
    )

# ── /remove_card ──────────────────────────────────────────────────────────────
async def handle_remove_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/remove_card <name> format=<fmt> — Completely purge a card from catalog & all user inventories."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text(
            "Usage: /remove_card <name> format=<ipl|odi|test|wwe|fifa|pkl>\n"
            "Example: /remove_card Tilak Varma format=odi\n"
            "Optionally specify id=<player_id> to target exact player ID."
        )
        return
    params = {}
    name_parts = []
    for a in args:
        if '=' in a:
            k, v = a.split('=', 1)
            params[k.lower()] = v.strip()
        else:
            name_parts.append(a)
    fmt = params.get('format', '').lower()
    # Check if last word of name_parts is a format
    if not fmt and name_parts and name_parts[-1].lower() in ('ipl', 'odi', 'test', 'wwe', 'fifa', 'pkl', 'kabaddi'):
        fmt = name_parts.pop().lower()
        if fmt == 'kabaddi':
            fmt = 'pkl'
    name_query = ' '.join(name_parts)
    if not fmt:
        await update.effective_message.reply_text("❌ Please specify format: format=ipl|odi|test|wwe|fifa|pkl")
        return
    if fmt == 'kabaddi':
        fmt = 'pkl'
    if fmt not in ('ipl', 'odi', 'test', 'wwe', 'fifa', 'pkl'):
        await update.effective_message.reply_text("❌ Invalid format. Use: ipl, odi, test, wwe, fifa, pkl")
        return

    from database import get_db, remove_from_card_catalog, purge_card_from_all_users, _invalidate_card_pool_cache
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    import re
    db = get_db()
    target_pid = params.get('id') or params.get('player_id')
    if target_pid:
        player = await db.players.find_one({"player_id": target_pid})
        if not player:
            await update.effective_message.reply_text(f"❌ Player ID `{target_pid}` not found.", parse_mode='Markdown')
            return
    else:
        if not name_query:
            await update.effective_message.reply_text("❌ Please provide a player name or player ID.")
            return
        pattern = re.compile(re.escape(name_query), re.IGNORECASE)
        players = await db.players.find({"name": pattern}).to_list(10)
        if not players:
            await update.effective_message.reply_text(f"❌ No player found matching '{name_query}'.")
            return
        exact = [p for p in players if p.get('name', '').strip().lower() == name_query.strip().lower()]
        target_candidates = exact if exact else players
        has_card = [p for p in target_candidates if fmt in p.get('cards', {})]
        if len(has_card) == 1:
            player = has_card[0]
        elif len(exact) == 1:
            player = exact[0]
        elif len(players) == 1:
            player = players[0]
        else:
            buttons = [
                [InlineKeyboardButton(f"• {p['name']} ({p.get('player_id', '')})", callback_data=f"adm_card|rem|{p['player_id']}|{fmt}|0|common")]
                for p in players[:8]
            ]
            await update.effective_message.reply_text(
                f"Multiple players found for *{name_query}*. Tap to remove {fmt.upper()} card:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode='Markdown'
            )
            return

    pid = player['player_id']
    cat_removed = await remove_from_card_catalog(pid, fmt)
    purged_count = await purge_card_from_all_users(pid, fmt)
    _invalidate_card_pool_cache()

    if not cat_removed and purged_count == 0:
        await update.effective_message.reply_text(
            f"ℹ️ *{player['name']}* did not have an {fmt.upper()} card in the catalog or in user inventories.",
            parse_mode='Markdown'
        )
        return

    await update.effective_message.reply_text(
        f"🗑️ *Card Purged!*\n"
        f"*{player['name']}* ({fmt.upper()})\n"
        f"• Removed from Card Catalog & Packs: {'✅' if cat_removed else '⚠️ (Not in catalog)'}\n"
        f"• Deleted from User Inventories: *{purged_count}* copies",
        parse_mode='Markdown'
    )

# ── /gift ─────────────────────────────────────────────────────────────────────
async def handle_gift_coins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/gift <telegram_user_id> <amount> — Admin only."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if len(args) < 2:
        await update.effective_message.reply_text("Usage: /gift <telegram_id> <amount>")
        return
    try:
        target_id = int(args[0])
        amount    = int(args[1])
    except ValueError:
        await update.effective_message.reply_text("❌ Both telegram_id and amount must be numbers.")
        return
    if amount <= 0:
        await update.effective_message.reply_text("❌ Amount must be positive.")
        return
    from database import gift_card_coins
    new_bal = await gift_card_coins(target_id, amount)
    await update.effective_message.reply_text(
        f"✅ Gifted *{amount}🪙* to user `{target_id}`\nNew balance: *{new_bal}🪙*",
        parse_mode='Markdown'
    )

# ── /gift_pack ────────────────────────────────────────────────────────────────
async def handle_gift_pack(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/gift_pack <pack_name> <telegram_id> — Give one pack to a specific user. Admin only.
    Pack names: basic_cricket, premium_cricket, elite_cricket,
                basic_football, premium_football, elite_football,
                basic_wwe, premium_wwe, elite_wwe
    Example: /gift_pack premium_cricket 123456789
    """
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if len(args) < 2:
        await update.effective_message.reply_text(
            "Usage: /gift_pack <pack_name> <telegram_id>\n"
            "Pack names: basic_cricket, premium_cricket, elite_cricket,\n"
            "            basic_football, premium_football, elite_football,\n"
            "            basic_wwe, premium_wwe, elite_wwe,\n"
            "            basic_pkl, premium_pkl, elite_pkl\n"
            "Example: /gift_pack premium_cricket 123456789"
        )
        return
    pack_key = args[0].lower()
    valid_tiers  = ('basic', 'premium', 'elite')
    valid_sports = ('cricket', 'football', 'wwe', 'kabaddi', 'pkl')
    parts = pack_key.split('_', 1)
    if len(parts) != 2 or parts[0] not in valid_tiers or parts[1] not in valid_sports:
        await update.effective_message.reply_text(
            f"❌ Invalid pack name '{pack_key}'.\nUse: basic_cricket, premium_football, elite_wwe, elite_pkl, etc."
        )
        return
    try:
        target_id = int(args[1])
    except ValueError:
        await update.effective_message.reply_text("❌ Telegram ID must be a number.")
        return

    tier = parts[0]
    sport = 'kabaddi' if parts[1] == 'pkl' else parts[1]
    db_pack_key = f"{tier}_{sport}"

    from database import add_pack_to_user
    new_count = await add_pack_to_user(target_id, db_pack_key)
    RARITY_EMOJI_MAP = {"basic": "🟦", "premium": "🟣", "elite": "🟡"}
    SPORT_LABEL = {'cricket': 'Cricket', 'football': 'FIFA', 'wwe': 'WWE Men', 'kabaddi': 'PKL'}
    sport_name = SPORT_LABEL.get(sport, sport.title())
    await update.effective_message.reply_text(
        f"✅ Gifted *{RARITY_EMOJI_MAP.get(tier, '📦')} {tier.title()} {sport_name} Pack* to user `{target_id}`\n"
        f"They now have *{new_count}* pack(s) of this type.",
        parse_mode='Markdown'
    )

# ── /add_packall ─────────────────────────────────────────────────────────────
async def handle_add_packall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/add_packall <pack_type> — Give one pack of type to all users. Admin only."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text(
            "Usage: /add_packall <basic|premium|elite>_<cricket|football|wwe|pkl>\nExample: /add_packall premium_cricket"
        )
        return
    pack_key = args[0].lower()
    valid_tiers  = ('basic', 'premium', 'elite')
    valid_sports = ('cricket', 'football', 'wwe', 'kabaddi', 'pkl')
    parts = pack_key.split('_', 1)
    if len(parts) != 2 or parts[0] not in valid_tiers or parts[1] not in valid_sports:
        await update.effective_message.reply_text(
            "❌ Invalid pack type. Format: <basic|premium|elite>_<cricket|football|wwe|pkl>\n"
            "Example: premium_cricket, elite_pkl"
        )
        return
    tier = parts[0]
    sport = 'kabaddi' if parts[1] == 'pkl' else parts[1]
    db_pack_key = f"{tier}_{sport}"

    await update.effective_message.reply_text(f"⏳ Gifting packs to all users...")
    from database import add_pack_to_all_users
    count = await add_pack_to_all_users(db_pack_key)
    PACK_EMOJI = {'basic': '🟦', 'premium': '🟣', 'elite': '🟡'}
    SPORT_LABEL = {'cricket': 'Cricket', 'football': 'FIFA', 'wwe': 'WWE Men', 'kabaddi': 'PKL'}
    await update.effective_message.reply_text(
        f"✅ Gifted *{PACK_EMOJI[tier]} {tier.title()} {SPORT_LABEL[sport]} Pack* to *{count}* users!",
        parse_mode='Markdown'
    )

# ── /bban & /unbban ───────────────────────────────────────────────────────────
async def handle_ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bban <user_id> [reason] — Ban a user from the bot. Admin only."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text("Usage: `/bban <user_id> [reason]`", parse_mode="Markdown")
        return
    try:
        target_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("❌ Invalid user ID.")
        return
    from database import is_admin
    if await is_admin(target_id):
        await update.effective_message.reply_text("❌ You cannot ban an Admin or Mod!")
        return
    reason = " ".join(args[1:]) if len(args) > 1 else "Banned by admin"
    from database import ban_user
    await ban_user(target_id, reason)

    await update.effective_message.reply_text(
        f"🚫 User <code>{target_id}</code> has been <b>banned</b>.\nReason: {reason}",
        parse_mode="HTML"
    )

async def handle_unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/unbban <user_id> — Unban a user. Admin only."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text("Usage: `/unbban <user_id>`", parse_mode="Markdown")
        return

    try:
        target_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("❌ Invalid user ID.")
        return
    from database import unban_user
    await unban_user(target_id)
    await update.effective_message.reply_text(
        f"✅ User <code>{target_id}</code> has been <b>unbanned</b>.",
        parse_mode="HTML"
    )


# ═══════════════════════════════════════════════════════════════════════════
# PKL ADMIN COMMANDS
# ═══════════════════════════════════════════════════════════════════════════

async def add_player_pkl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /add_playerpkl name=Pardeep Narwal cap=99 raider=99 ldef=75 rdef=75 ar=92 ovr=99 rarity=legend image=URL

    Adds or updates a PKL player in the database.
    stats are stored in stats.pkl.{captain,raider,left_defender,right_defender,all_rounder}
    cards entry stored in cards.pkl.{rarity,ovr,image}
    """
    if not await check_admin(update):
        return

    text = update.effective_message.text
    for cmd in ["/add_playerpkl", "/addplayerpkl"]:
        text = text.replace(cmd, "").strip()

    if not text or "=" not in text:
        await update.effective_message.reply_text(
            "⚠️ *PKL Player Usage:*\n\n"
            "`/add_playerpkl name=Pardeep Narwal cap=99 raider=99 ldef=75 rdef=75 ar=92 ovr=99 rarity=legend image=URL`\n\n"
            "Rarities: `common` `rare` `epic` `legend`",
            parse_mode="Markdown"
        )
        return

    import re
    keys = "name|cap|raider|ldef|rdef|ar|ovr|rarity|image"
    pattern = rf'({keys})\s*=\s*(.*?)(?=\s+(?:{keys})\s*=|$)'
    raw = text + " "
    parsed = {m.group(1).lower(): m.group(2).strip()
              for m in re.finditer(pattern, raw, re.IGNORECASE | re.DOTALL)}

    required = ["name", "ovr", "rarity", "image"]
    missing = [k for k in required if k not in parsed]
    if missing:
        await update.effective_message.reply_text(f"❌ Missing fields: {', '.join(missing)}")
        return

    name    = parsed["name"]
    ovr     = int(parsed["ovr"])
    rarity  = parsed["rarity"].lower()
    image   = parsed["image"]
    cap     = int(parsed.get("cap",    0))
    raider  = int(parsed.get("raider", 0))
    ldef    = int(parsed.get("ldef",   0))
    rdef    = int(parsed.get("rdef",   0))
    ar      = int(parsed.get("ar",     0))

    if rarity not in ("common", "rare", "epic", "legend"):
        await update.effective_message.reply_text("❌ Rarity must be: common / rare / epic / legend")
        return

    # Build collision-free player_id
    _, player_id = await _resolve_or_make_player_id(name, "PL_", "kabaddi")

    from database import get_db, clear_player_cache
    db = get_db()

    player_doc = {
        "player_id": player_id,
        "name":      name,
        "sport":     "kabaddi",
        "stats": {
            "pkl": {
                "captain":        cap,
                "raider":         raider,
                "left_defender":  ldef,
                "right_defender": rdef,
                "all_rounder":    ar,
            }
        },
        "cards": {
            "pkl": {
                "rarity": rarity,
                "ovr":    ovr,
                "image":  image,
            }
        },
        "pkl_active": True,
    }

    await db.players.update_one(
        {"player_id": player_id},
        {"$set": player_doc},
        upsert=True
    )
    clear_player_cache()

    await update.effective_message.reply_text(
        f"✅ *PKL Player saved!*\n"
        f"🤸 *{name}* | OVR {ovr} | {rarity.title()}\n"
        f"📋 Stats — Cap: {cap} | Raider: {raider} | L-Def: {ldef} | R-Def: {rdef} | AR: {ar}",
        parse_mode="Markdown"
    )


async def remove_player_pkl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/rem_playerpkl <name> — Remove a PKL player (sets pkl_active=False)."""
    if not await check_admin(update):
        return
    args = context.args
    if not args:
        await update.effective_message.reply_text("Usage: `/rem_playerpkl Player Name`", parse_mode="Markdown")
        return

    name = " ".join(args)
    from database import get_db, clear_player_cache
    db = get_db()
    result = await db.players.update_one(
        {"name": {"$regex": f"^{name}$", "$options": "i"}, "sport": "kabaddi"},
        {"$set": {"pkl_active": False}}
    )
    clear_player_cache()
    if result.modified_count:
        await update.effective_message.reply_text(f"✅ *{name}* removed from PKL pool.", parse_mode="Markdown")
    else:
        await update.effective_message.reply_text(f"❌ PKL player *{name}* not found.", parse_mode="Markdown")


async def update_image_pkl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/update_imagepkl Name URL (or send photo with caption /update_imagepkl Name)"""
    if not await check_admin(update): return
    msg = update.effective_message
    if not msg: return
    import re
    raw_text = msg.caption or msg.text or ""
    text = re.sub(r'^/update_?imagepkl(@\w+)?\s*', '', raw_text, flags=re.IGNORECASE).strip()

    photo_fid = None
    url = None
    if msg.photo:
        photo_fid = msg.photo[-1].file_id
        name = text
    else:
        parts = text.rsplit(" ", 1)
        if len(parts) < 2 or not parts[1].strip().lower().startswith(("http://", "https://")):
            await msg.reply_text("Usage: /update_imagepkl Name URL (or attach photo with caption)")
            return
        name, url = parts[0].strip(), parts[1].strip()

    if not name:
        await msg.reply_text("Usage: /update_imagepkl Name URL (or attach photo with caption)")
        return

    p = await _resolve_player_or_prompt(
        msg,
        update.effective_user.id,
        name,
        "kabaddi",
        {"type": "update_image", "format": "pkl", "url": url, "photo_fid": photo_fid},
        action_label="update their PKL image",
        not_found_msg=f"❌ PKL player not found: {name}",
    )
    if not p:
        return

    _, resp_text, use_md = await _apply_image_update(
        context.bot, update.effective_chat.id, p, "pkl", url=url, photo_fid=photo_fid
    )
    await msg.reply_text(resp_text, parse_mode="Markdown" if use_md else None)


# ═══════════════════════════════════════════════════════════════════════════
# /botstatus — Mod-only bot health command
# ═══════════════════════════════════════════════════════════════════════════

_BOT_START_TIME: float = __import__("time").time()
_BOTSTATUS_LAST_RUN: float = 0.0

async def handle_botstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/botstatus — Show bot health metrics. Mod-only."""
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return

    import time, asyncio
    global _BOTSTATUS_LAST_RUN
    now = time.time()
    if now - _BOTSTATUS_LAST_RUN < 5.0:
        await update.effective_message.reply_text("⏳ Please wait 5s before checking /botstatus again.")
        return
    _BOTSTATUS_LAST_RUN = now

    from database import get_botstatus_data, get_db

    msg = await update.effective_message.reply_text("⏳ Fetching status…")

    try:
        # DB ping
        db = get_db()
        t0 = time.perf_counter()
        await db.command("ping")
        ping_ms = int((time.perf_counter() - t0) * 1000)

        # Bot status data (concurrent DB queries)
        data = await get_botstatus_data()

        # Uptime
        uptime_secs = int(time.time() - _BOT_START_TIME)
        hours, rem = divmod(uptime_secs, 3600)
        mins  = rem // 60
        uptime_str = f"{hours}h {mins}m"

        # Active match breakdown
        modes_order = ["ODI", "IPL", "Test", "FIFA", "WWE", "PKL"]
        mode_lines = ""
        if data["active_total"] > 0:
            for m in modes_order:
                cnt = data["active_modes"].get(m, 0)
                if cnt:
                    mode_lines += f"   {'🏏' if m in ('ODI','IPL','Test') else '⚽' if m=='FIFA' else '🤼' if m=='WWE' else '🤸'} {m}: {cnt}\n"
        else:
            mode_lines = "   _None_\n"

        # Try CPU/memory (psutil)
        perf_lines = ""
        try:
            import psutil
            cpu = await asyncio.to_thread(psutil.cpu_percent, 0.2)
            mem_mb = psutil.Process().memory_info().rss // (1024 * 1024)
            load_warn = " ⚠️" if cpu > 85 else ""
            perf_lines = (
                f"\n⚙️ *Performance*\n"
                f"   🧠 CPU: `{cpu:.0f}%`{load_warn}\n"
                f"   💾 Memory: `{mem_mb} MB`\n"
                f"   🏓 DB Ping: `{ping_ms} ms`\n"
                f"   ⏱️ Uptime: `{uptime_str}`\n"
            )
        except ImportError:
            perf_lines = (
                f"\n⚙️ *Performance*\n"
                f"   🏓 DB Ping: `{ping_ms} ms`\n"
                f"   ⏱️ Uptime: `{uptime_str}`\n"
                f"   _(psutil not installed — CPU/memory unavailable)_\n"
            )

        text = (
            f"🤖 *Bot Status*\n"
            f"━━━━━━━━━━━━━━━━━━\n"
            f"👥 Total Users: `{data['total_users']:,}`\n"
            f"🃏 Total Cards: `{data['total_cards']:,}`\n"
            f"\n🎮 Active Matches: `{data['active_total']}`\n"
            f"{mode_lines}"
            f"⚡ Active Mini Cricket: `{data.get('active_mini_cric', 0)}`\n"
            f"\n📦 Cache\n"
            f"   🗂️ Players: `{data['cache_size']} / {data['cache_max']}`\n"
            f"{perf_lines}"
            f"━━━━━━━━━━━━━━━━━━"
        )

        await msg.edit_text(text, parse_mode="Markdown")

    except Exception as e:
        await msg.edit_text(f"❌ Error fetching status: {e}")


# ═══════════════════════════════════════════════════════════════════════════
# ACHIEVEMENT COMMANDS — Mod-only
# ═══════════════════════════════════════════════════════════════════════════

async def handle_add_achievement(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /add_achievement <user_id> <achievement text>
    Adds an achievement to a user's profile. Mod-only.
    """
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return

    args = context.args
    if not args or len(args) < 2:
        await update.effective_message.reply_text(
            "Usage: `/add_achievement <user_id> <achievement text>`\n"
            "Example: `/add_achievement 123456789 🏆 Season 1 Tournament Winner`",
            parse_mode="Markdown"
        )
        return

    try:
        target_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("❌ Invalid user ID.")
        return

    achievement_text = " ".join(args[1:]).strip()
    if not achievement_text:
        await update.effective_message.reply_text("❌ Achievement text cannot be empty.")
        return

    from database import add_achievement, get_db
    db = get_db()
    # Verify user exists
    doc = await db.users.find_one({"user_id": target_id}, {"user_id": 1})
    if not doc:
        await update.effective_message.reply_text(f"❌ User `{target_id}` not found in DB.", parse_mode="Markdown")
        return

    total = await add_achievement(target_id, achievement_text)
    await update.effective_message.reply_text(
        f"✅ Achievement added to user `{target_id}`!\n"
        f"🏅 *{achievement_text}*\n"
        f"_Total achievements: {total}_",
        parse_mode="Markdown"
    )


async def handle_rem_achievement(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /rem_achievement <user_id> <number>
    Removes achievement #N from a user. Mod-only.
    """
    user = update.effective_user
    from database import is_admin
    if not await is_admin(user.id):
        return

    args = context.args
    if not args or len(args) < 2:
        await update.effective_message.reply_text(
            "Usage: `/rem_achievement <user_id> <number>`\n"
            "Example: `/rem_achievement 123456789 1`",
            parse_mode="Markdown"
        )
        return

    try:
        target_id = int(args[0])
        index     = int(args[1])
    except ValueError:
        await update.effective_message.reply_text("❌ Invalid user ID or number.")
        return

    from database import remove_achievement
    success, msg_text = await remove_achievement(target_id, index)
    if success:
        await update.effective_message.reply_text(
            f"✅ Removed achievement #{index} from user `{target_id}`:\n🗑️ _{msg_text}_",
            parse_mode="Markdown"
        )
    else:
        await update.effective_message.reply_text(f"❌ {msg_text}")

# ── Admin Card Selection Callback ────────────────────────────────────────────
async def cb_admin_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    from database import is_admin, get_player, update_card_catalog, add_to_card_catalog, _invalidate_card_pool_cache
    if not await is_admin(query.from_user.id):
        await query.answer("⛔ Admin only.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split("|")
    if len(parts) != 6:
        await query.edit_message_text("❌ Invalid action data.")
        return
    _, action, player_id, fmt, ovr_str, rarity = parts
    ovr = int(ovr_str)
    player = await get_player(player_id)
    if not player:
        await query.edit_message_text("❌ Player not found.")
        return
    RARITY_EMOJI = {'common': '⚪', 'rare': '🔵', 'epic': '🟣', 'legend': '🟡'}
    if action == "upd":
        success = await update_card_catalog(player_id, fmt, ovr, rarity)
        _invalidate_card_pool_cache()
        if not success:
            await query.edit_message_text(f"❌ '{player['name']}' has no {fmt.upper()} card in catalog yet. Use /add_card first.")
            return
        await query.edit_message_text(
            f"✅ Updated card:\n*{player['name']}* ({fmt.upper()})\nOVR: {ovr} | {RARITY_EMOJI.get(rarity, '')} {rarity.title()}",
            parse_mode='Markdown'
        )
    elif action == "add":
        success = await add_to_card_catalog(player_id, fmt, ovr, rarity)
        _invalidate_card_pool_cache()
        if not success:
            await query.edit_message_text(f"❌ *{player['name']}* already has an {fmt.upper()} card in catalog.", parse_mode='Markdown')
            return
        await query.edit_message_text(
            f"✅ Added to card catalog:\n*{player['name']}* ({fmt.upper()})\nOVR: {ovr} | {RARITY_EMOJI.get(rarity, '')} {rarity.title()}",
            parse_mode='Markdown'
        )
    elif action == "rem":
        from database import remove_from_card_catalog, purge_card_from_all_users
        success = await remove_from_card_catalog(player_id, fmt)
        purged = await purge_card_from_all_users(player_id, fmt)
        _invalidate_card_pool_cache()
        if not success and purged == 0:
            await query.edit_message_text(f"ℹ️ *{player['name']}* had no {fmt.upper()} card in catalog or user inventories.", parse_mode='Markdown')
            return
        await query.edit_message_text(
            f"🗑️ *Card Purged!*\n*{player['name']}* ({fmt.upper()})\n• Removed from catalog: {'✅' if success else '⚠️'}\n• Purged copies: *{purged}*",
            parse_mode='Markdown'
        )


# ═══════════════════════════════════════════════════════════════════════════
# Special Edition (✨ Mythical) Commands
# ═══════════════════════════════════════════════════════════════════════════

async def handle_create_edition(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /create name=Gautam Gambhir edition=2011 world cup ovr=92 rarity=mythical format=odi image=URL
    Creates a new Special Edition card in db.edition_cards.
    """
    if not await check_admin(update): return
    raw = update.message.text
    import re
    text = re.sub(r'^\s*/create\s*', '', raw, flags=re.I).strip()
    if not text:
        await update.message.reply_text(
            "**Usage:**\n`/create name=Gautam Gambhir edition=2011 world cup ovr=92 rarity=mythical format=odi image=URL`",
            parse_mode="Markdown"
        )
        return

    text_clean = re.sub(r'\s*=\s*', '=', text) + ' '
    first_eq = text_clean.find('=')
    if first_eq != -1:
        prefix = text_clean[:first_eq].strip().split()
        if len(prefix) > 1:
            name_part = " ".join(prefix[:-1])
            key_part = prefix[-1]
            rest_part = text_clean[first_eq:]
            text_clean = f"name={name_part} {key_part}{rest_part}"

    pattern = r'(name|edition|ovr|rarity|format|image|player_id)\s*=\s*(.*?)(?=\s+(?:name|edition|ovr|rarity|format|image|player_id)\s*=|$) '[:-1]
    matches = re.finditer(pattern, text_clean, re.I | re.DOTALL)
    parsed = {m.group(1).lower(): m.group(2).strip() for m in matches}

    name = parsed.get("name")
    edition = parsed.get("edition")
    if not name or not edition:
        await update.message.reply_text("❌ Missing required fields: `name` and `edition` are required.", parse_mode="Markdown")
        return

    try:
        ovr = int(parsed.get("ovr", 90))
    except ValueError:
        ovr = 90

    fmt = parsed.get("format", "odi").lower()
    image_url = parsed.get("image", "")

    from database import add_edition_card, search_players_by_name
    player_id = parsed.get("player_id")
    if not player_id:
        p_matches = await search_players_by_name(name)
        if p_matches:
            player_id = p_matches[0]["player_id"]
        else:
            player_id = re.sub(r'[^a-zA-Z0-9_]+', '_', name.upper()).strip('_')

    slug = f"{name}_{edition}".lower()
    edition_id = re.sub(r'[^a-z0-9_]+', '_', slug).strip('_')

    card_data = {
        "edition_id": edition_id,
        "player_id": player_id,
        "player_name": name,
        "edition": edition,
        "ovr": ovr,
        "rarity": "mythical",
        "format": fmt,
        "image_url": image_url,
    }
    await add_edition_card(card_data)

    preview_text = (
        f"✨ *Special Edition Card Created!*\n\n"
        f"👤 *Player:* {name}\n"
        f"🏆 *Edition:* {edition}\n"
        f"🆔 *Edition ID:* `{edition_id}`\n"
        f"⚡ *Format:* {fmt.upper()} | *OVR:* {ovr} | *Rarity:* ✨ Mythical\n"
        f"🖼️ *Image:* {image_url or '_None_'}"
    )
    await update.message.reply_text(preview_text, parse_mode="Markdown")


async def handle_drop_edition(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /drop <edition_id> or /drop name=... edition=...
    Deletes an edition card definition from db.edition_cards.
    """
    if not await check_admin(update): return
    raw = update.message.text.replace("/drop", "").strip()
    if not raw:
        await update.message.reply_text("Usage:\n`/drop <edition_id>`\n`/drop Gautam Gambhir edition=2011 world cup`", parse_mode="Markdown")
        return

    edition_id = raw.strip()
    import re
    if "edition=" in raw.lower() or " " in raw:
        clean = re.sub(r'\s*=\s*', '=', raw)
        parts = re.split(r'\bedition=', clean, flags=re.I)
        if len(parts) > 1:
            name = parts[0].strip()
            ed = parts[1].strip()
            edition_id = re.sub(r'[^a-z0-9_]+', '_', f"{name}_{ed}".lower()).strip('_')

    from database import delete_edition_card, get_edition_card
    card = await get_edition_card(edition_id)
    if not card:
        await update.message.reply_text(f"❌ Edition card `{edition_id}` not found in catalog.", parse_mode="Markdown")
        return

    await delete_edition_card(edition_id)
    await update.message.reply_text(f"🗑 Special Edition card deleted:\n✨ *{card.get('player_name')}* ({card.get('edition')}) [`{edition_id}`]", parse_mode="Markdown")


async def handle_editionlist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /editionlist — View all special edition cards.
    """
    if not await check_admin(update): return
    from database import get_all_editions
    editions = await get_all_editions()
    if not editions:
        await update.message.reply_text("ℹ️ No Special Edition cards in catalog yet. Use `/create` to create one.", parse_mode="Markdown")
        return

    lines = [f"✨ *Special Edition Catalog* ({len(editions)} cards)\n━━━━━━━━━━━━━━━━━━"]
    for i, ed in enumerate(editions, 1):
        lines.append(
            f"{i}. ✨ *{esc(ed.get('player_name', 'Unknown'))}* — _{esc(ed.get('edition', ''))}_\n"
            f"   Format: `{ed.get('format', 'odi').upper()}` | OVR: `{ed.get('ovr', 90)}`\n"
            f"   ID: <code>{ed.get('edition_id')}</code>\n"
        )
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def handle_addplayercard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /addplayercard <user_id> <edition_id>
    Grants a special edition card to a specific user (max 1 copy).
    """
    if not await check_admin(update): return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Usage:\n`/addplayercard <user_id> <edition_id>`", parse_mode="Markdown")
        return

    try:
        target_id = int(args[0])
    except ValueError:
        await update.message.reply_text("❌ Invalid user ID.")
        return

    edition_id = args[1].strip()
    from database import add_edition_card_to_user
    success, msg = await add_edition_card_to_user(target_id, edition_id)
    if success:
        await update.message.reply_text(f"✅ {msg}\nGiven to User: `{target_id}`", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"⚠️ {msg}", parse_mode="Markdown")


async def handle_takeplayercard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /takeplayercard <user_id> <edition_id>
    Removes a special edition card from a specific user.
    """
    if not await check_admin(update): return
    args = context.args or []
    if len(args) < 2:
        await update.message.reply_text("Usage:\n`/takeplayercard <user_id> <edition_id>`", parse_mode="Markdown")
        return

    try:
        target_id = int(args[0])
    except ValueError:
        await update.message.reply_text("❌ Invalid user ID.")
        return

    edition_id = args[1].strip()
    from database import remove_edition_card_from_user
    success = await remove_edition_card_from_user(target_id, edition_id)
    if success:
        await update.message.reply_text(f"✅ Removed Special Edition card `{edition_id}` from user `{target_id}`.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"⚠️ User `{target_id}` does not own Special Edition card `{edition_id}`.", parse_mode="Markdown")


# ═══════════════════════════════════════════════════════════════════════════
# Special Edition Offer System Commands (Admin)
# ═══════════════════════════════════════════════════════════════════════════

async def handle_add_offer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /add_offer <Name> Edition = <Edition> submit=<Rarity> count=<Count> duration=<Days>
    Example:
    /add_offer Gautam Gambhir Edition = 2011 world cup submit=legend count=20 duration =7
    """
    if not await check_admin(update): return
    raw = update.message.text.replace("/add_offer", "").strip()
    if not raw:
        await update.message.reply_text(
            "**Usage:**\n`/add_offer <Name> Edition = <Edition> submit=<Rarity> count=<Count> duration=<Days>`\n\n"
            "**Example:**\n`/add_offer Gautam Gambhir Edition = 2011 world cup submit=legend count=20 duration =7`",
            parse_mode="Markdown"
        )
        return

    import re, time
    text_clean = re.sub(r'\s*=\s*', '=', raw)

    name_match = re.search(r'\bname=([^\s=]+(?: [^\s=]+)*?)(?=\s+\w+=|$)', text_clean, re.I)
    edition_match = re.search(r'\bedition=([^\s=]+(?: [^\s=]+)*?)(?=\s+\w+=|$)', text_clean, re.I)
    submit_match = re.search(r'\bsubmit=(\w+)', text_clean, re.I)
    count_match = re.search(r'\bcount=(\d+)', text_clean, re.I)
    duration_match = re.search(r'\bduration=(\d+)', text_clean, re.I)

    if name_match:
        name = name_match.group(1).strip()
    else:
        before_ed = re.split(r'\bedition=', text_clean, flags=re.I)
        name = before_ed[0].strip() if len(before_ed) > 1 else ""

    edition = edition_match.group(1).strip() if edition_match else ""
    submit_rarity = submit_match.group(1).lower() if submit_match else "legend"
    submit_count = int(count_match.group(1)) if count_match else 20
    duration_days = int(duration_match.group(1)) if duration_match else 7

    if not name or not edition:
        await update.message.reply_text("❌ Missing name or edition. Please specify both.", parse_mode="Markdown")
        return

    from database import get_edition_card, get_all_editions, get_active_offer, set_active_offer
    slug = re.sub(r'[^a-z0-9_]+', '_', f"{name}_{edition}".lower()).strip('_')
    ed_card = await get_edition_card(slug)
    if not ed_card:
        all_eds = await get_all_editions()
        ed_card = next(
            (e for e in all_eds if e.get("player_name", "").lower() == name.lower() and e.get("edition", "").lower() == edition.lower()),
            None
        )

    if not ed_card:
        await update.message.reply_text(
            f"❌ Special Edition card *{name}* ({edition}) not found in catalog!\n"
            f"Please create it first using `/create` before adding an offer.",
            parse_mode="Markdown"
        )
        return

    cur_offer = await get_active_offer()
    if cur_offer and time.time() < cur_offer.get("expires_at", 0):
        await update.message.reply_text(
            f"⚠️ An offer is already active:\n"
            f"✨ *{cur_offer.get('player_name')}* ({cur_offer.get('edition')})\n\n"
            f"Only 1 offer is allowed at a time. Please remove it first using `/remove_offer`.",
            parse_mode="Markdown"
        )
        return

    offer_data = {
        "edition_id": ed_card["edition_id"],
        "player_id": ed_card.get("player_id"),
        "player_name": ed_card["player_name"],
        "edition": ed_card["edition"],
        "format": ed_card.get("format", "odi"),
        "ovr": ed_card.get("ovr", 90),
        "image_url": ed_card.get("image_url", ""),
        "submit_rarity": submit_rarity,
        "submit_count": submit_count,
        "duration_days": duration_days,
        "created_at": time.time(),
        "expires_at": time.time() + (duration_days * 86400),
        "claimed_users": []
    }
    await set_active_offer(offer_data)

    msg = (
        f"🎉 *Special Edition Offer Activated!*\n\n"
        f"✨ *Reward Card:* {ed_card['player_name']} ({ed_card['edition']})\n"
        f"⚡ *Format:* {ed_card.get('format', 'odi').upper()} | *OVR:* {ed_card.get('ovr', 90)}\n"
        f"📥 *Requirement:* Submit {submit_count} {submit_rarity.title()} cards\n"
        f"⏳ *Duration:* {duration_days} days\n\n"
        f"Users can now claim this offer in bot PM via `/offer`!"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")


async def handle_remove_offer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /remove_offer — Removes the current active Special Edition offer.
    """
    if not await check_admin(update): return
    from database import get_active_offer, remove_active_offer
    cur = await get_active_offer()
    if not cur:
        await update.message.reply_text("ℹ️ No active offer to remove.")
        return
    await remove_active_offer()
    await update.message.reply_text(f"🗑 Current offer for ✨ *{cur.get('player_name')}* ({cur.get('edition')}) has been removed.", parse_mode="Markdown")


# ═══════════════════════════════════════════════════════════════════════════
# /add_rolefifa <Name> <Position>
# ═══════════════════════════════════════════════════════════════════════════

async def add_role_fifa_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/add_rolefifa <Name> <Position>"""
    if not await check_admin(update): return
    text = update.message.text
    for prefix in ("/add_rolefifa", "/addrolefifa"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    if not text:
        await update.message.reply_text("Usage: `/add_rolefifa Name Position`\nPositions: GK, CB, LB, RB, CDM, CM, CAM, LM, RM, LW, RW, CF, ST", parse_mode="Markdown")
        return
    parts = text.rsplit(" ", 1)
    if len(parts) < 2:
        await update.message.reply_text("Usage: `/add_rolefifa Name Position`", parse_mode="Markdown")
        return
    name, pos_input = parts[0].strip(), parts[1].strip().upper()
    from config import POSITIONS_FIFA
    valid_positions = set(p.upper() for p in POSITIONS_FIFA)
    if pos_input not in valid_positions:
        await update.message.reply_text(f"❌ Invalid FIFA position: `{pos_input}`\nValid: {', '.join(sorted(valid_positions))}", parse_mode="Markdown")
        return
    from database import search_players_by_name, save_player
    results = await search_players_by_name(name, sport="football")
    if not results:
        results = await search_players_by_name(name)
    if not results:
        await update.message.reply_text(f"❌ Player not found: {name}")
        return
    p = results[0]
    current = p.get("positions", [])
    if pos_input in [c.upper() for c in current]:
        await update.message.reply_text(f"⚠️ *{p['name']}* already has position *{pos_input}*.", parse_mode="Markdown")
        return
    current.append(pos_input)
    p["positions"] = current
    await save_player(p)
    await update.message.reply_text(f"✅ Added *{pos_input}* to *{esc(p['name'])}*.\nUpdated positions: {', '.join(current)}", parse_mode="Markdown")


async def rem_role_fifa_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/rem_rolefifa <Name> <Position>"""
    if not await check_admin(update): return
    text = update.message.text
    for prefix in ("/rem_rolefifa", "/remove_rolefifa", "/remrolefifa", "/removerolefifa"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    if not text:
        await update.message.reply_text("Usage: `/rem_rolefifa Name Position`\nPositions: GK, CB, LB, RB, CDM, CM, CAM, LM, RM, LW, RW, CF, ST", parse_mode="Markdown")
        return
    parts = text.rsplit(" ", 1)
    if len(parts) < 2:
        await update.message.reply_text("Usage: `/rem_rolefifa Name Position`", parse_mode="Markdown")
        return
    name, pos_input = parts[0].strip(), parts[1].strip().upper()
    from config import POSITIONS_FIFA
    valid_positions = set(p.upper() for p in POSITIONS_FIFA)
    if pos_input not in valid_positions:
        await update.message.reply_text(f"❌ Invalid FIFA position: `{pos_input}`\nValid: {', '.join(sorted(valid_positions))}", parse_mode="Markdown")
        return
    from database import search_players_by_name, save_player
    results = await search_players_by_name(name, sport="football")
    if not results:
        results = await search_players_by_name(name)
    if not results:
        await update.message.reply_text(f"❌ Player not found: {name}")
        return
    p = results[0]
    current = p.get("positions", [])
    found = next((pos for pos in current if pos.upper() == pos_input), None)
    if not found:
        curr_str = ', '.join(current) if current else 'None'
        await update.message.reply_text(f"⚠️ *{p['name']}* does not have position *{pos_input}*.\nCurrent positions: {curr_str}", parse_mode="Markdown")
        return
    current.remove(found)
    p["positions"] = current
    await save_player(p)
    curr_str = ', '.join(current) if current else 'None'
    await update.message.reply_text(f"✅ Removed *{found}* from *{esc(p['name'])}*.\nUpdated positions: {curr_str}", parse_mode="Markdown")
