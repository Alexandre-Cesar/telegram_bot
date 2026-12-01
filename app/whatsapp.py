"""Envio unidirecional do relatório diário para o WhatsApp via HTTP puro (httpx)."""
import httpx

from . import config


def configurado() -> bool:
    if not config.WPP_PROVIDER:
        return False
    if config.WPP_PROVIDER == "callmebot":
        return bool(config.WPP_DESTINOS_CALLMEBOT)
    if config.WPP_PROVIDER == "evolution":
        return bool(config.WPP_API_URL and config.WPP_API_KEY and config.WPP_PHONES)
    if config.WPP_PROVIDER == "meta":
        return bool(config.WPP_META_PHONE_ID and config.WPP_API_KEY and config.WPP_PHONES)
    return False


def enviar_relatorio(texto: str):
    """Envia o relatório para todos os números configurados no modo escolhido."""
    if not configurado():
        return

    if config.WPP_PROVIDER == "callmebot":
        # Formato no .env: WPP_DESTINOS_CALLMEBOT=5561999998888:123456,5561988887777:654321
        for item in config.WPP_DESTINOS_CALLMEBOT:
            fone, _, apikey = item.partition(":")
            if not (fone.strip() and apikey.strip()):
                continue
            resp = httpx.get(
                "https://api.callmebot.com/whatsapp.php",
                params={"phone": fone.strip(), "text": texto, "apikey": apikey.strip()},
                timeout=30,
            )
            resp.raise_for_status()

    elif config.WPP_PROVIDER == "evolution":
        # Compatível com Evolution API v2: POST {WPP_API_URL}/message/sendText/{WPP_INSTANCE}
        url = f"{config.WPP_API_URL.rstrip('/')}/message/sendText/{config.WPP_INSTANCE}"
        headers = {"apikey": config.WPP_API_KEY, "Content-Type": "application/json"}
        for fone in config.WPP_PHONES:
            resp = httpx.post(url, headers=headers, json={"number": fone, "text": texto}, timeout=30)
            resp.raise_for_status()

    elif config.WPP_PROVIDER == "meta":
        # API Oficial da Meta (WhatsApp Cloud API)
        url = f"https://graph.facebook.com/v21.0/{config.WPP_META_PHONE_ID}/messages"
        headers = {"Authorization": f"Bearer {config.WPP_API_KEY}", "Content-Type": "application/json"}
        for fone in config.WPP_PHONES:
            payload = {
                "messaging_product": "whatsapp",
                "to": fone,
                "type": "text",
                "text": {"body": texto},
            }
            resp = httpx.post(url, headers=headers, json=payload, timeout=30)
            resp.raise_for_status()