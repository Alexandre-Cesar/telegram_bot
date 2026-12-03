import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InputFile, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

from . import config, flow

TZ = ZoneInfo("America/Sao_Paulo")


def _autorizado(user_id: int) -> bool:
    return not config.ALLOWED_USER_IDS or user_id in config.ALLOWED_USER_IDS


def _teclado(botoes: list[str] | list[list[str]] | None):
    if not botoes:
        return ReplyKeyboardRemove()
    linhas = botoes if isinstance(botoes[0], list) else [[b] for b in botoes]
    return ReplyKeyboardMarkup(linhas, resize_keyboard=True, one_time_keyboard=True)


async def _enviar_pdf_supervisores(bot, pdf_bytes: bytes, pdf_filename: str, caption: str):
    for sup_id in config.SUPERVISOR_USER_IDS:
        try:
            doc = InputFile(pdf_bytes, filename=pdf_filename)
            await bot.send_document(chat_id=sup_id, document=doc, caption=caption)
        except Exception as e:  # noqa: BLE001
            print(f"erro ao enviar PDF ao supervisor {sup_id}:", repr(e))


async def _responder(update: Update, context: ContextTypes.DEFAULT_TYPE, replies: list[flow.Reply]):
    msg = update.effective_message
    for r in replies:
        if r.pdf_bytes and r.pdf_filename:
            doc = InputFile(r.pdf_bytes, filename=r.pdf_filename)
            await msg.reply_document(document=doc, caption=r.text, reply_markup=_teclado(r.buttons))
        else:
            await msg.reply_text(r.text, reply_markup=_teclado(r.buttons))

        if r.supervisor_pdf_bytes and r.supervisor_pdf_filename:
            await _enviar_pdf_supervisores(
                context.bot,
                r.supervisor_pdf_bytes,
                r.supervisor_pdf_filename,
                r.supervisor_caption or "📋 Relatório Diário de Sinalização",
            )


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(f"Seu ID no Telegram: {update.effective_user.id}")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not _autorizado(uid):
        await update.effective_message.reply_text("Acesso não autorizado. Envie /id para ver seu código.")
        return
    await _responder(update, context, flow.receber_texto(uid, ""))


async def cmd_cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if _autorizado(uid):
        await _responder(update, context, flow.cancelar(uid))


async def cmd_relatorio(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if _autorizado(uid):
        await _responder(update, context, flow.iniciar_relatorio(uid))


async def on_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not _autorizado(user.id):
        return
    msg = update.effective_message
    tg_file = await (msg.photo[-1].get_file() if msg.photo else msg.document.get_file())
    conteudo = bytes(await tg_file.download_as_bytearray())
    nome = user.full_name or user.username or str(user.id)
    await _responder(update, context, flow.receber_foto(user.id, nome, conteudo))


async def on_texto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not _autorizado(user.id):
        return
    await _responder(update, context, flow.receber_texto(user.id, update.effective_message.text or ""))


async def _loop_relatorio_21h(app: Application):
    ultimo_disparo_data = ""
    while True:
        await asyncio.sleep(30)
        if not config.RELATORIO_HORARIO:
            continue
        agora = datetime.now(TZ)
        hoje = agora.strftime("%Y-%m-%d")
        if agora.strftime("%H:%M") == config.RELATORIO_HORARIO and ultimo_disparo_data != hoje:
            ultimo_disparo_data = hoje
            try:
                relatorios_pdf = flow.fechar_relatorios_automaticos()
                for pdf_bytes, pdf_nome, legenda in relatorios_pdf:
                    await _enviar_pdf_supervisores(app.bot, pdf_bytes, pdf_nome, legenda)
            except Exception as e:  # noqa: BLE001
                print("erro no fechamento automático das 21h:", repr(e))


async def _post_init(app: Application):
    asyncio.create_task(_loop_relatorio_21h(app))


def main():
    app = ApplicationBuilder().token(config.TELEGRAM_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("cancelar", cmd_cancelar))
    app.add_handler(CommandHandler("relatorio", cmd_relatorio))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_foto))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_texto))
    print("Bot de sinalização v1.0 rodando...")
    app.run_polling()


if __name__ == "__main__":
    main()