"""
Dirshaye Bill Splitter — Telegram Bot
======================================
Local development version: uses polling (no webhook / public URL needed).
Run with:  python bot.py

.env format:
    TELEGRAM_BOT_TOKEN=123456:ABC-your-token
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_FILE = Path(__file__).resolve().parent / "111.log"
_fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
_fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
_fh.setFormatter(_fmt)
_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)
logging.root.setLevel(logging.INFO)
logging.root.addHandler(_fh)
logging.root.addHandler(_sh)

log = logging.getLogger("dirshaye")
log.info("=" * 60)
log.info("Dirshaye bot starting — %s", datetime.now().isoformat())

# ---------------------------------------------------------------------------
# Load .env
# ---------------------------------------------------------------------------

def _load_dotenv() -> None:
    p = Path(__file__).resolve().parent / ".env"
    if not p.exists():
        log.warning(".env not found at %s", p)
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
    log.info(".env loaded")


_load_dotenv()

BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
FLASK_PORT: int = int(os.getenv("PORT", "5000"))

if not BOT_TOKEN:
    log.error("TELEGRAM_BOT_TOKEN is missing — set it in .env or as an environment variable")

# ---------------------------------------------------------------------------
# Imports
# ---------------------------------------------------------------------------

from flask import Flask, jsonify, request
from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

# ---------------------------------------------------------------------------
# Persistence — sessions.json
# ---------------------------------------------------------------------------

SESSIONS_FILE = Path(__file__).resolve().parent / "sessions.json"


def _load_disk() -> tuple:
    if not SESSIONS_FILE.exists():
        return {}, {}
    try:
        data = json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))
        sessions = data.get("sessions", {})
        states = data.get("states", {})
        log.info("Loaded %d sessions from disk", len(sessions))
        return sessions, states
    except Exception as exc:
        log.error("Failed to load sessions.json: %s", exc)
        return {}, {}


def _save_disk() -> None:
    try:
        SESSIONS_FILE.write_text(
            json.dumps({"sessions": sessions, "states": states}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        log.error("Failed to save sessions.json: %s", exc)


sessions: Dict[str, Any]
states: Dict[str, Optional[str]]
sessions, states = _load_disk()


def _fresh_session() -> Dict:
    return {"vat": 0.0, "service": 0.0, "orders": {}}


def _get_session(chat_id: int) -> Dict:
    key = str(chat_id)
    if key not in sessions:
        sessions[key] = _fresh_session()
        _save_disk()
    return sessions[key]


def _get_state(chat_id: int) -> Optional[str]:
    return states.get(str(chat_id))


def _set_state(chat_id: int, state: str) -> None:
    states[str(chat_id)] = state
    _save_disk()


def _clear_state(chat_id: int) -> None:
    states.pop(str(chat_id), None)
    _save_disk()

# ---------------------------------------------------------------------------
# Keyboard
# ---------------------------------------------------------------------------

def _menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("➕ Add Person"),  KeyboardButton("📄 View Bill")],
            [KeyboardButton("⚙️ Set VAT"),     KeyboardButton("⚙️ Set Service")],
            [KeyboardButton("🧮 Calculate"),   KeyboardButton("🔄 Reset")],
        ],
        resize_keyboard=True,
    )


def _share_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("📤 Share Bill", callback_data="share:{}".format(chat_id))
    ]])

# ---------------------------------------------------------------------------
# Bill logic
# ---------------------------------------------------------------------------

def compute_bill(orders: Dict, vat: float, service: float) -> Dict:
    multiplier = 1 + vat / 100 + service / 100
    people = []
    grand_total = 0.0
    for name, amounts in orders.items():
        subtotal = sum(amounts)
        total = subtotal * multiplier
        grand_total += total
        people.append({
            "name": name,
            "amounts": amounts,
            "subtotal": round(subtotal, 2),
            "total": round(total, 2),
        })
    return {
        "vat_pct": vat,
        "service_pct": service,
        "multiplier": round(multiplier, 6),
        "people": people,
        "grand_total": round(grand_total, 2),
    }


def _view_bill_text(session: Dict) -> str:
    orders = session["orders"]
    if not orders:
        return "📭 No orders yet.\n\nUse *➕ Add Person* to get started."
    lines = ["📄 *Current Orders*\n"]
    grand = 0.0
    for name, amounts in orders.items():
        sub = sum(amounts)
        grand += sub
        items = " + ".join("{:.2f}".format(a) for a in amounts)
        lines.append("👤 *{}*\n   {} = *{:.2f}*\n".format(name, items, sub))
    lines.append("📊 Subtotal: *{:.2f}*".format(grand))
    lines.append("🏷 VAT: *{}%*  |  Service: *{}%*".format(
        session["vat"], session["service"]
    ))
    return "\n".join(lines)


def _calculate_bill_text(session: Dict) -> str:
    orders = session["orders"]
    if not orders:
        return "📭 No orders to calculate."
    result = compute_bill(orders, session["vat"], session["service"])
    lines = ["🧾 *Final Bill*\n"]
    for p in result["people"]:
        lines.append("👤 *{}*:  {:.2f}  →  *{:.2f}*".format(
            p["name"], p["subtotal"], p["total"]
        ))
    lines.append("\n💵 *Grand Total: {:.2f}*".format(result["grand_total"]))
    extras = []
    if session["vat"]:
        extras.append("VAT {}%".format(session["vat"]))
    if session["service"]:
        extras.append("Service {}%".format(session["service"]))
    if extras:
        lines.append("_Includes {}_".format(" + ".join(extras)))
    return "\n".join(lines)


def _shareable_bill_text(session: Dict) -> str:
    orders = session["orders"]
    if not orders:
        return "No orders to share."
    result = compute_bill(orders, session["vat"], session["service"])
    now = datetime.now().strftime("%d %b %Y, %H:%M")
    lines = [
        "Dirshaye Bill Split — {}".format(now),
        "─────────────────────────",
    ]
    for p in result["people"]:
        lines.append("  {} → {:.2f}".format(p["name"], p["total"]))
    lines.append("─────────────────────────")
    lines.append("  Grand Total: {:.2f}".format(result["grand_total"]))
    extras = []
    if session["vat"]:
        extras.append("VAT {}%".format(session["vat"]))
    if session["service"]:
        extras.append("Service {}%".format(session["service"]))
    if extras:
        lines.append("  ({})".format(" + ".join(extras)))
    lines.append("\nSplit with @DirshayeBot")
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Inline helpers
# ---------------------------------------------------------------------------

def _inline_equal_split(parts: List[str]) -> Optional[str]:
    try:
        if len(parts) == 2:
            total = float(parts[0])
            count = int(parts[1])
            if count <= 0:
                return None
            each = total / count
            return "🧾 Equal Split\n\nTotal: {:.2f}\nPeople: {}\nEach pays: {:.2f}".format(
                total, count, each
            )
    except (ValueError, IndexError):
        pass
    return None


def _inline_named_split(parts: List[str]) -> Optional[str]:
    if len(parts) < 2 or len(parts) % 2 != 0:
        return None
    try:
        people = []
        for i in range(0, len(parts), 2):
            name = parts[i]
            amount = float(parts[i + 1])
            people.append((name, amount))
    except ValueError:
        return None
    total = sum(a for _, a in people)
    lines = ["🧾 Quick Bill Split\n"]
    for name, amount in people:
        lines.append("  {} → {:.2f}".format(name, amount))
    lines.append("\nTotal: {:.2f}".format(total))
    lines.append("\nSplit with @DirshayeBot")
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# Telegram handlers
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    sessions[str(chat_id)] = _fresh_session()
    _clear_state(chat_id)
    is_group = update.effective_chat.type in ("group", "supergroup")
    log.info("[TG] /start — chat_id=%s is_group=%s", chat_id, is_group)
    if is_group:
        await update.message.reply_text(
            "👋 *Dirshaye Bill Splitter is here!*\n\n"
            "Use the menu below to split your bill.\n"
            "Anyone in this group can add their orders.",
            parse_mode="Markdown",
            reply_markup=_menu(),
        )
    else:
        await update.message.reply_text(
            "👋 *Welcome to Dirshaye Bill Splitter!*\n\n"
            "Split restaurant bills with VAT and service charge.\n\n"
            "Tap a button to begin:",
            parse_mode="Markdown",
            reply_markup=_menu(),
        )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text.strip()
    chat_id = update.effective_chat.id
    user = update.effective_user
    session = _get_session(chat_id)
    state = _get_state(chat_id)
    user_label = "@{}".format(user.username) if user.username else user.first_name
    log.info("[TG] chat_id=%s user=%s state=%s text=%r", chat_id, user_label, state, text)

    if text == "➕ Add Person":
        _set_state(chat_id, "adding")
        await update.message.reply_text(
            "👤 *Add a person's order*\n\n"
            "Format: `Name amount1, amount2, ...`\n\n"
            "Examples:\n`Alice 150, 75, 200`\n`John Doe 100, 50`",
            parse_mode="Markdown",
        )
        return

    if text == "⚙️ Set VAT":
        _set_state(chat_id, "vat")
        await update.message.reply_text(
            "🏷 *Set VAT percentage*\n\nCurrent: *{}%*\n\nEnter a number between 0 and 100:".format(
                session["vat"]
            ),
            parse_mode="Markdown",
        )
        return

    if text == "⚙️ Set Service":
        _set_state(chat_id, "service")
        await update.message.reply_text(
            "🏷 *Set Service Charge*\n\nCurrent: *{}%*\n\nEnter a number between 0 and 100:".format(
                session["service"]
            ),
            parse_mode="Markdown",
        )
        return

    if text == "📄 View Bill":
        await update.message.reply_text(
            _view_bill_text(session), parse_mode="Markdown", reply_markup=_menu()
        )
        return

    if text == "🧮 Calculate":
        bill_text = _calculate_bill_text(session)
        if session["orders"]:
            await update.message.reply_text(
                bill_text,
                parse_mode="Markdown",
                reply_markup=_share_keyboard(chat_id),
            )
        else:
            await update.message.reply_text(
                bill_text, parse_mode="Markdown", reply_markup=_menu()
            )
        return

    if text == "🔄 Reset":
        sessions[str(chat_id)] = _fresh_session()
        _clear_state(chat_id)
        log.info("[TG] Reset — chat_id=%s by %s", chat_id, user_label)
        await update.message.reply_text(
            "🔄 *Reset complete.*\nAll orders and settings cleared.",
            parse_mode="Markdown",
            reply_markup=_menu(),
        )
        return

    if state == "adding":
        await _do_add_person(update, session, text, chat_id, user_label)
    elif state == "vat":
        await _do_set_percent(update, session, text, "vat", "VAT", chat_id)
    elif state == "service":
        await _do_set_percent(update, session, text, "service", "Service charge", chat_id)
    else:
        await update.message.reply_text(
            "👉 Use the menu buttons below.", reply_markup=_menu()
        )


async def handle_share_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    try:
        chat_id = int(query.data.split(":")[1])
    except (IndexError, ValueError):
        await query.answer("Invalid share request.", show_alert=True)
        return
    session = sessions.get(str(chat_id))
    if not session or not session["orders"]:
        await query.answer("No bill to share.", show_alert=True)
        return
    shareable = _shareable_bill_text(session)
    await context.bot.send_message(chat_id=query.message.chat_id, text=shareable)
    log.info("[TG] Bill shared for chat_id=%s", chat_id)


async def handle_inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.inline_query.query.strip()
    user = update.inline_query.from_user
    log.info("[INLINE] user=%s query=%r", user.username or user.first_name, query)
    results = []

    if not query:
        results.append(InlineQueryResultArticle(
            id="hint_equal",
            title="Equal split  —  e.g. 300 3",
            description="Total then number of people",
            input_message_content=InputTextMessageContent(
                "Usage: @DirshayeBot total people\nExample: @DirshayeBot 300 3"
            ),
        ))
        results.append(InlineQueryResultArticle(
            id="hint_named",
            title="Named split  —  e.g. Alice 100 Bob 200",
            description="Alternating name and amount",
            input_message_content=InputTextMessageContent(
                "Usage: @DirshayeBot Name1 amount1 Name2 amount2\nExample: @DirshayeBot Alice 100 Bob 200"
            ),
        ))
        await update.inline_query.answer(results, cache_time=0)
        return

    parts = query.split()
    equal_result = _inline_equal_split(parts)
    if equal_result:
        results.append(InlineQueryResultArticle(
            id="equal_split",
            title="Equal Split",
            description=equal_result.split("\n")[-1],
            input_message_content=InputTextMessageContent(equal_result),
        ))

    named_result = _inline_named_split(parts)
    if named_result:
        total_line = [l for l in named_result.split("\n") if "Total" in l]
        results.append(InlineQueryResultArticle(
            id="named_split",
            title="Named Bill Split",
            description=total_line[0] if total_line else "Named split",
            input_message_content=InputTextMessageContent(named_result),
        ))

    if not results:
        results.append(InlineQueryResultArticle(
            id="invalid",
            title="Invalid format",
            description="Try: 300 3  or  Alice 100 Bob 200",
            input_message_content=InputTextMessageContent(
                "Invalid format.\n\nTry:\n  Equal: @DirshayeBot 300 3\n  Named: @DirshayeBot Alice 100 Bob 200"
            ),
        ))

    await update.inline_query.answer(results, cache_time=0)


async def _do_add_person(
    update: Update,
    session: Dict,
    text: str,
    chat_id: int,
    user_label: str,
) -> None:
    # Strip trailing commas from each token so "150," parses as "150"
    tokens = [t.rstrip(",") for t in text.split()]
    split_at: Optional[int] = None

    # Walk forward: find the FIRST token that looks like a number.
    # Everything before it is the name; everything from it onward is amounts.
    for i in range(1, len(tokens)):
        try:
            float(tokens[i].rstrip(","))
            split_at = i
            break
        except ValueError:
            continue

    if not split_at:
        await update.message.reply_text(
            "❌ *Could not parse that.*\n\nFormat: `Name amount1, amount2`\nExample: `John Doe 100, 200`",
            parse_mode="Markdown",
        )
        return

    name = " ".join(tokens[:split_at]).strip()
    try:
        amounts: List[float] = [float(t) for t in tokens[split_at:]]
    except ValueError:
        await update.message.reply_text(
            "❌ *Invalid amounts.* Use numbers separated by commas.",
            parse_mode="Markdown",
        )
        return

    if not name or not amounts:
        await update.message.reply_text("❌ *Missing name or amounts.*", parse_mode="Markdown")
        return

    if any(a < 0 for a in amounts):
        await update.message.reply_text("❌ *Amounts cannot be negative.*", parse_mode="Markdown")
        return

    session["orders"].setdefault(name, []).extend(amounts)
    _clear_state(chat_id)
    _save_disk()

    subtotal = sum(session["orders"][name])
    log.info("[TG] Added person=%r amounts=%s subtotal=%.2f by %s", name, amounts, subtotal, user_label)
    await update.message.reply_text(
        "✅ *{}* added\nItems: {}\nRunning subtotal: *{:.2f}*".format(
            name,
            ", ".join("{:.2f}".format(a) for a in amounts),
            subtotal,
        ),
        parse_mode="Markdown",
        reply_markup=_menu(),
    )


async def _do_set_percent(
    update: Update,
    session: Dict,
    text: str,
    field: str,
    label: str,
    chat_id: int,
) -> None:
    try:
        value = float(text.replace("%", "").strip())
    except ValueError:
        await update.message.reply_text(
            "❌ *Invalid.* Enter a number like `15` or `15%`.",
            parse_mode="Markdown",
        )
        return
    if not (0 <= value <= 100):
        await update.message.reply_text(
            "❌ *{} must be between 0 and 100.*".format(label),
            parse_mode="Markdown",
        )
        return
    session[field] = value
    _clear_state(chat_id)
    _save_disk()
    log.info("[TG] Set %s=%.2f%%", field, value)
    await update.message.reply_text(
        "✅ *{} set to {}%*".format(label, value),
        parse_mode="Markdown",
        reply_markup=_menu(),
    )

# ---------------------------------------------------------------------------
# Flask test/debug endpoints (runs in a background thread)
# ---------------------------------------------------------------------------

flask_app = Flask(__name__)


@flask_app.route("/", methods=["GET"])
@flask_app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "ok": True,
        "status": "running",
        "bot_configured": bool(BOT_TOKEN),
        "active_sessions": len(sessions),
        "sessions_file": str(SESSIONS_FILE),
    })


@flask_app.route("/test/calculate", methods=["POST"])
def test_calculate():
    body = request.get_json(force=True) or {}
    vat = body.get("vat", 0)
    service = body.get("service", 0)
    orders = body.get("orders", {})
    if not isinstance(orders, dict):
        return jsonify({"ok": False, "error": "orders must be a JSON object"}), 400
    for name, amounts in orders.items():
        if not isinstance(amounts, list) or not all(isinstance(a, (int, float)) for a in amounts):
            return jsonify({"ok": False, "error": "amounts for '{}' must be a list of numbers".format(name)}), 400
    try:
        result = compute_bill(orders, float(vat), float(service))
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({"ok": True, "result": result})


@flask_app.route("/test/sessions", methods=["GET"])
def test_sessions_list():
    return jsonify({
        "ok": True,
        "count": len(sessions),
        "sessions": {
            cid: {
                "vat": s["vat"],
                "service": s["service"],
                "people": list(s["orders"].keys()),
                "order_count": sum(len(v) for v in s["orders"].values()),
                "state": states.get(cid),
            }
            for cid, s in sessions.items()
        },
    })


@flask_app.route("/test/session/<int:chat_id>", methods=["GET"])
def test_session_get(chat_id: int):
    session = sessions.get(str(chat_id))
    if session is None:
        return jsonify({"ok": False, "error": "No session for chat_id {}".format(chat_id)}), 404
    return jsonify({
        "ok": True,
        "chat_id": chat_id,
        "state": states.get(str(chat_id)),
        "session": session,
    })


@flask_app.route("/test/session/<int:chat_id>", methods=["DELETE"])
def test_session_delete(chat_id: int):
    key = str(chat_id)
    if key in sessions:
        sessions.pop(key)
        states.pop(key, None)
        _save_disk()
        return jsonify({"ok": True, "message": "Session cleared"})
    return jsonify({"ok": False, "error": "No session found"}), 404


@flask_app.route("/test/logs", methods=["GET"])
def test_logs():
    try:
        n = int(request.args.get("lines", 50))
        if not LOG_FILE.exists():
            return jsonify({"ok": True, "lines": [], "message": "Log file not yet created"})
        all_lines = LOG_FILE.read_text(encoding="utf-8").splitlines()
        tail = all_lines[-n:]
        return jsonify({"ok": True, "total_lines": len(all_lines), "returned": len(tail), "lines": tail})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@flask_app.route("/test/bot-info", methods=["GET"])
def test_bot_info():
    async def _get_me():
        async with Bot(BOT_TOKEN) as bot:
            return await bot.get_me()
    try:
        me = asyncio.run(_get_me())
        return jsonify({"ok": True, "bot": {
            "id": me.id,
            "username": me.username,
            "first_name": me.first_name,
        }})
    except Exception as exc:
        log.exception("[TEST] /test/bot-info error")
        return jsonify({"ok": False, "error": str(exc)}), 500


@flask_app.errorhandler(404)
def not_found(e):
    return jsonify({
        "ok": False,
        "error": "Endpoint not found",
        "available_endpoints": [
            "GET  /health",
            "POST /test/calculate",
            "GET  /test/sessions",
            "GET  /test/session/<chat_id>",
            "DELETE /test/session/<chat_id>",
            "GET  /test/logs?lines=50",
            "GET  /test/bot-info",
        ]
    }), 404


def _run_flask() -> None:
    """Run Flask in a daemon thread so it dies when the bot stops."""
    log.info("Flask debug server listening on http://127.0.0.1:%d", FLASK_PORT)
    flask_app.run(host="127.0.0.1", port=FLASK_PORT, debug=False, use_reloader=False)

# ---------------------------------------------------------------------------
# Main — polling entry point
# ---------------------------------------------------------------------------

def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. Add it to .env and retry.")

    # Start Flask in background (optional — comment out if you don't need it)
    flask_thread = threading.Thread(target=_run_flask, daemon=True)
    flask_thread.start()

    # Build the PTB Application and start polling
    app: Application = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(handle_share_callback, pattern=r"^share:"))
    app.add_handler(InlineQueryHandler(handle_inline_query))

    log.info("Bot is running — polling for updates. Press Ctrl+C to stop.")
    app.run_polling(allowed_updates=["message", "callback_query", "inline_query"])


if __name__ == "__main__":
    main()