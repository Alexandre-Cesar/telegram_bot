"""Lê dados/registros.csv, consolida todos os serviços do dia, grava dados/relatorios.csv e envia."""
import csv
import re
import smtplib
import threading
import unicodedata
from collections import Counter
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from . import config
from .colunas import COLUNAS_RELATORIO
from .seguranca import detectar_mime, neutralizar_formula

TZ = ZoneInfo("America/Sao_Paulo")
_lock = threading.Lock()

ACOES_PLACA = ("Implantação", "Substituição", "Remoção")
TIPO_VERTICAL = "Sinal vertical (placa)"


def _caminho_registros() -> Path:
    return Path(config.DADOS_DIR) / "registros.csv"


def _caminho_relatorios() -> Path:
    pasta = Path(config.DADOS_DIR)
    pasta.mkdir(parents=True, exist_ok=True)
    return pasta / "relatorios.csv"


def _pasta_fotos() -> Path:
    return (Path(config.DADOS_DIR) / "fotos").resolve()


def _parse_m2(valor: str) -> float | None:
    if not valor or not valor.strip():
        return None
    try:
        return float(valor.strip().replace(config.CSV_DECIMAL, ".").replace(",", "."))
    except ValueError:
        return None


def _fmt_num(valor: float) -> str:
    """Formata número sem '.0' desnecessário e com vírgula decimal (ex: 12.0 -> '12', 12.5 -> '12,5')."""
    arredondado = round(valor, 2)
    if arredondado.is_integer():
        return str(int(arredondado))
    return f"{arredondado:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _slug_arquivo(texto: str, limite: int = 25) -> str:
    """Limpa acentos e caracteres especiais para montar um nome de anexo legível."""
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    limpo = re.sub(r"[^A-Za-z0-9]+", "_", sem_acento).strip("_")
    return limpo[:limite] or "item"


def _resolver_caminho_foto(link: str) -> Path | None:
    """Localiza o arquivo da foto em dados/fotos/ com trava contra leitura fora da pasta."""
    if not link:
        return None
    bruto = link.strip().lstrip("'")
    if not bruto or bruto.startswith(("http://", "https://")):
        return None
    if bruto.startswith("file://"):
        bruto = unquote(bruto.removeprefix("file:///").removeprefix("file://"))

    pasta_segura = _pasta_fotos()
    candidatos = [Path(bruto), pasta_segura / Path(bruto).name]
    for cand in candidatos:
        try:
            resolvido = cand.resolve()
        except OSError:
            continue
        if resolvido.is_file() and resolvido.is_relative_to(pasta_segura):
            return resolvido
    return None


def _coletar_anexos_fotos(servicos: list[dict]) -> list[tuple[Path, str]]:
    """Devolve lista de (caminho_no_disco, nome_amigavel_no_email) sem duplicar arquivos."""
    anexos: list[tuple[Path, str]] = []
    vistos: set[Path] = set()

    for idx, s in enumerate(servicos, start=1):
        acao_ou_tipo = (s.get("acao_servico") or s.get("tipo_sinal") or "servico").lstrip("'")
        detalhe = (s.get("modelo_placa") or s.get("material") or "").lstrip("'")
        rua = (s.get("rua") or "").lstrip("'")

        partes_nome = [f"{idx:03d}", _slug_arquivo(acao_ou_tipo, 15)]
        if detalhe:
            partes_nome.append(_slug_arquivo(detalhe, 12))
        if rua:
            partes_nome.append(_slug_arquivo(rua, 22))
        prefixo = "_".join(partes_nome)

        for etapa, coluna in (("antes", "link_foto_antes"), ("depois", "link_foto_depois")):
            caminho = _resolver_caminho_foto(s.get(coluna, ""))
            if caminho and caminho not in vistos:
                vistos.add(caminho)
                ext = caminho.suffix.lower() or ".jpg"
                anexos.append((caminho, f"{prefixo}_{etapa}{ext}"))

    return anexos


def _dividir_em_lotes(anexos: list[tuple[Path, str]], max_bytes: int) -> list[list[tuple[Path, str]]]:
    """Divide os anexos em lotes para não estourar o limite de ~25 MB dos servidores de e-mail."""
    if not anexos:
        return [[]]

    lotes: list[list[tuple[Path, str]]] = []
    lote_atual: list[tuple[Path, str]] = []
    bytes_atual = 0

    for caminho, nome_anexo in anexos:
        try:
            tamanho = caminho.stat().st_size
        except OSError:
            continue

        if lote_atual and (bytes_atual + tamanho > max_bytes):
            lotes.append(lote_atual)
            lote_atual = []
            bytes_atual = 0

        lote_atual.append((caminho, nome_anexo))
        bytes_atual += tamanho

    if lote_atual or not lotes:
        lotes.append(lote_atual)
    return lotes


def _identificar_placa(servico: dict) -> str:
    modelo = (servico.get("modelo_placa") or "").lstrip("'").strip()
    if modelo:
        return modelo
    categoria = (servico.get("categoria_vertical") or "").lstrip("'").strip()
    if categoria:
        return categoria
    return "Sem modelo"


def _contar_por_acao(servicos: list[dict], acao: str) -> list[tuple[str, int]]:
    itens = [_identificar_placa(s) for s in servicos if s.get("acao_servico") == acao]
    contagem = Counter(itens)
    return sorted(contagem.items(), key=lambda x: (-x[1], x[0]))


def _somar_materiais_m2(servicos_nao_placa: list[dict]) -> list[tuple[str, float]]:
    somas: dict[str, float] = {}
    nomes_exibicao: dict[str, str] = {}

    for s in servicos_nao_placa:
        mat_bruto = (s.get("material") or "").lstrip("'").strip() or "Material não informado"
        chave = mat_bruto.lower()
        if chave not in nomes_exibicao:
            nomes_exibicao[chave] = mat_bruto[:1].upper() + mat_bruto[1:]
        m2 = s.get("tamanho_m2_num") or 0.0
        somas[chave] = somas.get(chave, 0.0) + m2

    resultado = [(nomes_exibicao[ch], round(val, 2)) for ch, val in somas.items()]
    return sorted(resultado, key=lambda x: (-x[1], x[0]))


def _extrair_uid(usuario: str) -> str:
    return usuario.rsplit("(", 1)[-1].rstrip(")") if "(" in usuario else usuario


def usuarios_com_relatorio_hoje(data_str: str | None = None) -> set[str]:
    caminho = _caminho_relatorios()
    if not caminho.exists() or caminho.stat().st_size == 0:
        return set()

    alvo = data_str or datetime.now(TZ).strftime("%d/%m/%Y")
    enviados: set[str] = set()
    with open(caminho, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f, delimiter=config.CSV_DELIMITADOR):
            if (row.get("data_referencia") or "").strip() == alvo:
                uid = _extrair_uid(row.get("usuario", ""))
                if uid:
                    enviados.add(uid)
    return enviados


def ja_enviou_hoje(uid: str) -> bool:
    return str(uid) in usuarios_com_relatorio_hoje()


def listar_servicos_do_dia(uid: str | None = None, data_str: str | None = None) -> dict[str, list[dict]]:
    caminho = _caminho_registros()
    if not caminho.exists() or caminho.stat().st_size == 0:
        return {}

    alvo = data_str or datetime.now(TZ).strftime("%d/%m/%Y")
    agrupado: dict[str, list[dict]] = {}

    with open(caminho, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f, delimiter=config.CSV_DELIMITADOR):
            reg_em = (row.get("registrado_em") or "").strip()
            if not reg_em.startswith(alvo):
                continue

            row_uid = _extrair_uid(row.get("usuario", ""))
            if uid and row_uid != str(uid):
                continue

            item = dict(row)
            item["tamanho_m2_num"] = _parse_m2(row.get("tamanho_m2", ""))
            agrupado.setdefault(row_uid, []).append(item)

    return agrupado


def listar_servicos_usuario_hoje(uid: str) -> list[dict]:
    return listar_servicos_do_dia(uid=str(uid)).get(str(uid), [])


def consolidar(
    servicos: list[dict],
    encarregado: str,
    veiculo: str,
    ajudantes: str,
    modo_envio: str = "manual",
) -> dict:
    quebra_por_acao = {acao: _contar_por_acao(servicos, acao) for acao in ACOES_PLACA}

    implantacoes = sum(qtd for _, qtd in quebra_por_acao["Implantação"])
    substituicoes = sum(qtd for _, qtd in quebra_por_acao["Substituição"])
    remocoes = sum(qtd for _, qtd in quebra_por_acao["Remoção"])

    nao_placas = [
        s for s in servicos
        if (s.get("tipo_sinal") or "").strip() != TIPO_VERTICAL and not s.get("acao_servico")
    ]
    outros = len(nao_placas)
    materiais_m2 = _somar_materiais_m2(nao_placas)
    total_m2 = round(sum(s["tamanho_m2_num"] for s in servicos if s.get("tamanho_m2_num") is not None), 2)

    partes_placas_csv = []
    for acao in ACOES_PLACA:
        itens = quebra_por_acao[acao]
        if itens:
            interno = ", ".join(f"{placa}: {qtd}" for placa, qtd in itens)
            partes_placas_csv.append(f"{acao} [{interno}]")

    detalhe_mat_csv = " | ".join(f"{mat}: {_fmt_num(m2)}m²" for mat, m2 in materiais_m2) if materiais_m2 else "-"

    locais = []
    for s in servicos:
        rua = (s.get("rua") or "").lstrip("'")
        bairro = (s.get("bairro") or "").lstrip("'")
        loc = f"{rua} ({bairro})" if rua and bairro else (rua or bairro)
        if loc and loc not in locais:
            locais.append(loc)

    agora_str = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
    ultimo_reg = servicos[-1].get("registrado_em", agora_str) if servicos else agora_str
    data_ref = ultimo_reg.split(" ")[0] if " " in ultimo_reg else datetime.now(TZ).strftime("%d/%m/%Y")
    usuario = servicos[0].get("usuario", "-") if servicos else "-"

    return {
        "enviado_em": agora_str,
        "data_referencia": data_ref,
        "modo_envio": modo_envio,
        "usuario": usuario,
        "encarregado": encarregado,
        "veiculo": veiculo,
        "ajudantes": ajudantes,
        "total_servicos": len(servicos),
        "implantacoes": implantacoes,
        "substituicoes": substituicoes,
        "remocoes": remocoes,
        "detalhe_placas": " | ".join(partes_placas_csv) if partes_placas_csv else "-",
        "outros_servicos": outros,
        "total_m2": total_m2,
        "detalhe_materiais_m2": detalhe_mat_csv,
        "ruas_atendidas": " | ".join(locais) if locais else "-",
        "quebra_por_acao": quebra_por_acao,
        "materiais_m2": materiais_m2,
        "lista_locais": locais,
        "anexos_fotos": _coletar_anexos_fotos(servicos),
    }


def formatar_mensagem(resumo: dict) -> str:
    """Gera o texto limpo (usado no Telegram e no corpo principal do e-mail, sem anexos no Telegram)."""
    cabecalho = "📋 RELATÓRIO DIÁRIO DE SINALIZAÇÃO"
    if resumo["modo_envio"] == "automatico_21h":
        cabecalho += " (ENVIO AUTOMÁTICO)"

    ruas = "\n".join(f"  • {loc}" for loc in resumo["lista_locais"][:15]) or "  • Não informado"
    if len(resumo["lista_locais"]) > 15:
        ruas += f"\n  • ... (+{len(resumo['lista_locais']) - 15} locais)"

    linhas = [
        cabecalho,
        f"📅 Data: {resumo['data_referencia']}",
        f"👷 Encarregado: {resumo['encarregado']}",
        f"🚚 Veículo: {resumo['veiculo']}",
        f"🤝 Ajudantes: {resumo['ajudantes']}",
        "",
        f"📊 RESUMO DO DIA ({resumo['total_servicos']} serviço(s)):",
    ]

    blocos = [
        ("🟢 Implantações", resumo["implantacoes"], "Implantação"),
        ("🔄 Substituições", resumo["substituicoes"], "Substituição"),
        ("🔴 Remoções", resumo["remocoes"], "Remoção"),
    ]
    quebra = resumo.get("quebra_por_acao", {})
    for titulo, total, chave in blocos:
        linhas.append(f"  {titulo}: {total}")
        for placa, qtd in quebra.get(chave, []):
            linhas.append(f"     • {placa}: {qtd}")

    materiais_m2 = resumo.get("materiais_m2", [])
    if resumo["outros_servicos"] > 0 or materiais_m2:
        soma_nao_placa = sum(m2 for _, m2 in materiais_m2)
        sufixo_total = f" — {_fmt_num(soma_nao_placa)} m²" if soma_nao_placa > 0 else ""
        linhas.append(f"  🛣️ Outros / Horizontal ({resumo['outros_servicos']} serviço(s){sufixo_total}):")
        for material, m2 in materiais_m2:
            linhas.append(f"     • {material}: {_fmt_num(m2)}m²")

    linhas.extend(["", "📍 Locais atendidos:", ruas])
    return "\n".join(linhas)


def salvar_historico_csv(resumo: dict):
    caminho = _caminho_relatorios()

    def _fmt(v):
        if v is None:
            return ""
        if isinstance(v, float):
            return str(v).replace(".", config.CSV_DECIMAL)
        if isinstance(v, str):
            return neutralizar_formula(v)
        return str(v)

    linha = [_fmt(resumo.get(col)) for col in COLUNAS_RELATORIO]
    with _lock:
        if caminho.exists() and caminho.stat().st_size > 0:
            with open(caminho, newline="", encoding="utf-8-sig") as f:
                cabecalho_atual = next(csv.reader(f, delimiter=config.CSV_DELIMITADOR), [])
            if cabecalho_atual != COLUNAS_RELATORIO:
                caminho.rename(caminho.with_name(f"relatorios_antigo_{datetime.now(TZ):%Y%m%d_%H%M%S}.csv"))

        novo = not caminho.exists() or caminho.stat().st_size == 0
        with open(caminho, "w" if novo else "a", newline="",
                  encoding="utf-8-sig" if novo else "utf-8") as f:
            escritor = csv.writer(f, delimiter=config.CSV_DELIMITADOR)
            if novo:
                escritor.writerow(COLUNAS_RELATORIO)
            escritor.writerow(linha)


def email_configurado() -> bool:
    return bool(config.SMTP_HOST and config.SMTP_USER and config.SMTP_PASS and config.RELATORIO_EMAIL_DESTINO)


def _montar_mensagens_email(resumo: dict, texto: str) -> list[EmailMessage]:
    """Monta 1 ou mais e-mails anexando as fotos do dia (divide em partes só se passar de SMTP_MAX_MB)."""
    anexos = resumo.get("anexos_fotos", [])
    max_bytes = max(1, config.SMTP_MAX_MB) * 1024 * 1024
    lotes = _dividir_em_lotes(anexos, max_bytes)
    total_partes = len(lotes)
    assunto_base = f"Relatório Sinalização - {resumo['data_referencia']} - {resumo['encarregado']}"

    mensagens: list[EmailMessage] = []
    for indice, lote in enumerate(lotes, start=1):
        msg = EmailMessage()
        sufixo = f" (Fotos {indice}/{total_partes})" if total_partes > 1 else ""
        msg["Subject"] = f"{assunto_base}{sufixo}"
        msg["From"] = config.SMTP_USER
        msg["To"] = ", ".join(config.RELATORIO_EMAIL_DESTINO)

        if indice == 1:
            rodape = ""
            if anexos:
                rodape = f"\n\n📎 Total de fotos registradas no dia: {len(anexos)}"
                if total_partes > 1:
                    rodape += f" (enviadas em {total_partes} e-mails por limite de tamanho — Parte 1/{total_partes})."
            msg.set_content(texto + rodape)
        else:
            msg.set_content(
                f"Continuação das fotos do relatório diário de {resumo['encarregado']} "
                f"({resumo['data_referencia']}) — Parte {indice}/{total_partes}."
            )

        for caminho, nome_anexo in lote:
            try:
                conteudo = caminho.read_bytes()
            except OSError:
                continue
            mime = detectar_mime(conteudo) or "image/jpeg"
            maintype, _, subtype = mime.partition("/")
            msg.add_attachment(conteudo, maintype=maintype, subtype=subtype or "jpeg", filename=nome_anexo)

        mensagens.append(msg)

    return mensagens


def enviar_email(resumo: dict, texto: str):
    if not email_configurado():
        return

    mensagens = _montar_mensagens_email(resumo, texto)
    if config.SMTP_PORT == 465:
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=60) as srv:
            srv.login(config.SMTP_USER, config.SMTP_PASS)
            for msg in mensagens:
                srv.send_message(msg)
    else:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=60) as srv:
            srv.starttls()
            srv.login(config.SMTP_USER, config.SMTP_PASS)
            for msg in mensagens:
                srv.send_message(msg)