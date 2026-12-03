import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InputFile, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.constants import ChatAction  # adicione este import no topo do bot.py
from . import config, flow, state          # adicione 'state' no import da pasta app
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


EXTENSOES_IMAGEM = (".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif")


async def on_foto_comprimida(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bloqueia foto enviada pela galeria normal (que apaga o EXIF/GPS) e ensina a mandar como Arquivo."""
    if not _autorizado(update.effective_user.id):
        return
    await update.effective_message.reply_text(
        "⚠️ Foto comprimida detectada (o Telegram remove o GPS/metadados assim).\n\n"
        "Por favor, envie como ARQUIVO para manter os metadados originais:\n"
        "📎 Toque no clipe -> 📁 Arquivo -> Galeria (ou escolha a foto original)."
    )


async def on_arquivo_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Mostra aviso imediato antes de baixar os MBs da foto original."""
    user = update.effective_user
    if not _autorizado(user.id):
        return
    msg = update.effective_message
    doc = msg.document
    if not doc:
        return

    nome_arq = (doc.file_name or "").lower()
    mime_doc = (doc.mime_type or "").lower()
    if not (mime_doc.startswith("image/") or nome_arq.endswith(EXTENSOES_IMAGEM)):
        await msg.reply_text("Formato não suportado. Envie o arquivo da foto em JPG, PNG ou WEBP.")
        return

    aviso = await msg.reply_text("📥 Recebendo foto original em alta resolução, aguarde...")
    await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.UPLOAD_PHOTO)

    try:
        tg_file = await doc.get_file()
        conteudo = bytes(await tg_file.download_as_bytearray())
        nome = user.full_name or user.username or str(user.id)
        replies = await asyncio.to_thread(flow.receber_foto, user.id, nome, conteudo)
    finally:
        try:
            await aviso.delete()
        except Exception:  # noqa: BLE001
            pass

    await _responder(update, context, replies)


async def on_texto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Exibe mensagem de 'Analisando imagem...' na etapa da IA e ao gerar o PDF."""
    user = update.effective_user
    if not _autorizado(user.id):
        return

    msg = update.effective_message
    texto = (msg.text or "").strip()
    etapa_atual = state.get(str(user.id))["step"]

    aviso = None
    # 1) Etapa em que o Gemini faz o OCR da placa e do endereço
    if etapa_atual == "ACAO_INICIAL" and texto in (*flow.ACOES_SERVICO, flow.OPCAO_NAO_PLACA):
        aviso = await msg.reply_text("🔎 Analisando a imagem com IA (lendo endereço e placa), aguarde...")
        await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.TYPING)
    # 2) Etapas em que o bot monta o PDF com fotos ou dispara o e-mail com .zip
    elif (etapa_atual == "REL_AJUDANTES" and texto in (flow.SEM_AJUDANTES, flow.CONCLUIR_AJUDANTES)) or (
        etapa_atual == "REL_CONFIRMA" and texto == flow.ENVIAR_RELATORIO
    ):
        aviso = await msg.reply_text("⏳ Gerando relatório em PDF e preparando arquivos, aguarde...")
        await context.bot.send_chat_action(chat_id=msg.chat_id, action=ChatAction.UPLOAD_DOCUMENT)

    try:
        replies = await asyncio.to_thread(flow.receber_texto, user.id, texto)
    finally:
        if aviso is not None:
            try:
                await aviso.delete()
            except Exception:  # noqa: BLE001
                pass

    await _responder(update, context, replies)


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
    app.add_handler(MessageHandler(filters.PHOTO, on_foto_comprimida))
    app.add_handler(MessageHandler(filters.Document.ALL, on_arquivo_foto))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_texto))
    print("Bot de sinalização v1.0 rodando...")
    app.run_polling()


if __name__ == "__main__":
    main()
