import os
import re
import time
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.environ["ADMIN_IDS"].split(",")}
VALIDADE_DIAS = int(os.getenv("VALIDADE_DIAS", "30"))
DB_PATH = os.getenv("DB_PATH", "keys.db")
KEY_RE = re.compile(r"^[A-Z0-9-]{8,40}$")

bot_app = None


# ---------- Banco de dados ----------
def db():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS keys(
                key TEXT PRIMARY KEY, device TEXT, status TEXT,
                criada INTEGER, expira INTEGER)"""
        )
        c.execute("CREATE TABLE IF NOT EXISTS banidos(device TEXT PRIMARY KEY)")


def definir_status(key, status):
    expira = int(time.time()) + VALIDADE_DIAS * 86400 if status == "aprovada" else 0
    with db() as c:
        cur = c.execute(
            "UPDATE keys SET status=?, expira=? WHERE key=?", (status, expira, key)
        )
        return cur.rowcount > 0


# ---------- Bot do Telegram ----------
def eh_admin(update: Update):
    return update.effective_user and update.effective_user.id in ADMIN_IDS


async def botao(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id not in ADMIN_IDS:
        await q.answer("Sem permissão", show_alert=True)
        return
    acao, key = q.data.split(":", 1)
    novo = "aprovada" if acao == "ok" else "negada"
    definir_status(key, novo)
    await q.answer()
    await q.edit_message_text(f"Key {key}: {novo.upper()}")


async def cmd_liberar(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_admin(update) or not ctx.args:
        return
    key = ctx.args[0].upper()
    ok = definir_status(key, "aprovada")
    await update.message.reply_text("Liberada ✅" if ok else "Key não encontrada")


async def cmd_negar(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_admin(update) or not ctx.args:
        return
    key = ctx.args[0].upper()
    ok = definir_status(key, "negada")
    await update.message.reply_text("Negada ❌" if ok else "Key não encontrada")


async def cmd_banir(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_admin(update) or not ctx.args:
        return
    with db() as c:
        c.execute("INSERT OR IGNORE INTO banidos VALUES(?)", (ctx.args[0],))
    await update.message.reply_text("Aparelho banido 🚫")


async def cmd_pendentes(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not eh_admin(update):
        return
    with db() as c:
        rows = c.execute("SELECT key, device FROM keys WHERE status='pendente'").fetchall()
    if not rows:
        await update.message.reply_text("Nenhuma pendente.")
        return
    for r in rows:
        await update.message.reply_text(
            f"Key: {r['key']}\nAparelho: {r['device']}",
            reply_markup=teclado(r["key"]),
        )


def teclado(key):
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Aprovar", callback_data=f"ok:{key}"),
            InlineKeyboardButton("❌ Negar", callback_data=f"no:{key}"),
        ]]
    )


# ---------- Ciclo de vida: sobe o bot junto com a API ----------
@asynccontextmanager
async def lifespan(app):
    global bot_app
    init_db()
    bot_app = Application.builder().token(BOT_TOKEN).build()
    bot_app.add_handler(CommandHandler("liberar", cmd_liberar))
    bot_app.add_handler(CommandHandler("negar", cmd_negar))
    bot_app.add_handler(CommandHandler("banir", cmd_banir))
    bot_app.add_handler(CommandHandler("pendentes", cmd_pendentes))
    bot_app.add_handler(CallbackQueryHandler(botao))
    await bot_app.initialize()
    await bot_app.start()
    await bot_app.updater.start_polling()
    yield
    await bot_app.updater.stop()
    await bot_app.stop()
    await bot_app.shutdown()


api = FastAPI(lifespan=lifespan)


# ---------- API usada pelo jogo ----------
class Pedido(BaseModel):
    key: str
    device_id: str


@api.post("/pedir")
async def pedir(p: Pedido):
    key = p.key.upper().strip()
    dev = p.device_id.strip()[:100]
    if not KEY_RE.match(key):
        raise HTTPException(400, "key inválida")
    with db() as c:
        if c.execute("SELECT 1 FROM banidos WHERE device=?", (dev,)).fetchone():
            raise HTTPException(403, "bloqueado")
        if c.execute("SELECT 1 FROM keys WHERE key=?", (key,)).fetchone():
            raise HTTPException(409, "key já existe")
        recentes = c.execute(
            "SELECT COUNT(*) FROM keys WHERE device=? AND criada>?",
            (dev, int(time.time()) - 3600),
        ).fetchone()[0]
        if recentes >= 3:
            raise HTTPException(429, "muitos pedidos, tente mais tarde")
        c.execute(
            "INSERT INTO keys VALUES(?,?,?,?,?)",
            (key, dev, "pendente", int(time.time()), 0),
        )
    for admin in ADMIN_IDS:
        await bot_app.bot.send_message(
            admin,
            f"🔑 Novo pedido\nKey: {key}\nAparelho: {dev}",
            reply_markup=teclado(key),
        )
    return {"status": "pendente"}


@api.get("/status")
def status(key: str, device_id: str):
    with db() as c:
        r = c.execute(
            "SELECT * FROM keys WHERE key=? AND device=?",
            (key.upper().strip(), device_id.strip()),
        ).fetchone()
    if not r:
        raise HTTPException(404, "não encontrada")
    if r["status"] == "aprovada" and r["expira"] < time.time():
        return {"status": "expirada"}
    return {"status": r["status"]}
