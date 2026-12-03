"""Lê dados/registros.csv, consolida o dia, gera PDF com fotos, monta .zip de implantações e envia e-mail."""
import csv
import io
import re
import smtplib
import threading
import unicodedata
import zipfile
from collections import Counter
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from . import config, pdf_relatorio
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
    arredondado = round(valor, 2)
    if arredondado.is_integer():
        return str(int(arredondado))
    return f"{arredondado:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _slug_arquivo(texto: str, limite: int = 35, sep: str = "_") -> str:
    sem_acento = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode("ascii")
    limpo = re.sub(r"[^A-Za-z0-9]+", sep, sem_acento).strip(sep)
    return limpo[:limite] or "SINALIZACAO"


def _resolver_caminho_foto(link: str) -> Path | None:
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


def _nome_base_pasta_zip(servico: dict) -> str:
    """Usa o nome da rua; se não houver, usa bairro/RA ou cidade (sem numeração artificial)."""
    rua = (servico.get("rua") or "").lstrip("'").strip()
    bairro = (servico.get("bairro") or "").lstrip("'").strip()
    cidade = (servico.get("cidade") or "").lstrip("'").strip()

    if rua and bairro:
        escolhido = f"{rua}-{bairro}"
    else:
        escolhido = rua or bairro or cidade or "LOCAL-NAO-INFORMADO"

    return _slug_arquivo(escolhido, limite=45, sep="-").upper()


def _montar_itens_pdf_fotos(servicos: list[dict]) -> list[dict]:
    """Prepara os cards fotográficos para o gerador de PDF."""
    itens: list[dict] = []
    for idx, s in enumerate(servicos, start=1):
        foto_antes = _resolver_caminho_foto(s.get("link_foto_antes", ""))
        foto_depois = _resolver_caminho_foto(s.get("link_foto_depois", ""))
        if not foto_antes and not foto_depois:
            continue

        acao = (s.get("acao_servico") or "").lstrip("'").strip()
        tipo = (s.get("tipo_sinal") or "").lstrip("'").strip()
        if acao:
            placa = _identificar_placa(s)
            titulo = f"{acao} | Placa {placa}"
        else:
            mat = (s.get("material") or "").lstrip("'").strip()
            m2 = s.get("tamanho_m2_num")
            comp = f" - {mat}" if mat else ""
            if m2:
                comp += f" ({_fmt_num(m2)} m²)"
            titulo = f"{tipo or 'Serviço'}{comp}"

        rua = (s.get("rua") or "").lstrip("'").strip()
        bairro = (s.get("bairro") or "").lstrip("'").strip()
        cidade = (s.get("cidade") or "").lstrip("'").strip()
        partes_loc = [p for p in (rua, bairro, cidade) if p]
        local_str = " - ".join(partes_loc) or "Não informado"

        lat = (s.get("latitude") or "").strip()
        lon = (s.get("longitude") or "").strip()
        texto_placa = (s.get("texto_placa") or "").lstrip("'").strip()
        extras = []
        if lat and lon:
            extras.append(f"GPS: {lat}, {lon}")
        if texto_placa:
            extras.append(f"Placa: {texto_placa}")
        detalhe_extra = "   |   ".join(extras) if extras else "GPS: não informado"

        reg_em = (s.get("registrado_em") or "").strip()
        horario = reg_em.split(" ")[1] if " " in reg_em else reg_em

        itens.append({
            "numero": idx,
            "titulo": titulo,
            "horario": horario,
            "local": local_str,
            "detalhe_extra": detalhe_extra,
            "foto_antes": foto_antes,
            "foto_depois": foto_depois,
        })
    return itens


def _coletar_anexos_fotos(servicos: list[dict]) -> list[tuple[Path, str]]:
    """Coleta todas as fotos individuais do dia com nomes legíveis para o e-mail."""
    anexos: list[tuple[Path, str]] = []
    vistos: set[Path] = set()

    for idx, s in enumerate(servicos, start=1):
        acao_ou_tipo = (s.get("acao_servico") or s.get("tipo_sinal") or "servico").lstrip("'")
        detalhe = (s.get("modelo_placa") or s.get("material") or "").lstrip("'")
        rua = (s.get("rua") or s.get("bairro") or "").lstrip("'")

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


def gerar_zips_implantacoes(servicos: list[dict], resumo: dict, max_bytes: int) -> list[tuple[bytes, str]]:
    """Monta .zip contendo apenas Implantações fixado na hierarquia:
    <modelo_placa>/<local>/antes/foto.jpg
    <modelo_placa>/<local>/depois/foto.jpg
    """
    implantacoes = [
        s for s in servicos
        if (s.get("acao_servico") or "").strip() == "Implantação"
    ]
    # Ordena por modelo da placa (ex: B1, B2, S2...) para organizar as pastas na raiz do .zip
    implantacoes.sort(key=lambda s: _slug_arquivo(_identificar_placa(s), 20, sep="-").upper())

    grupos_implantacao: list[tuple[list[tuple[str, Path]], int]] = []
    nomes_usados: dict[str, int] = {}

    for s in implantacoes:
        foto_antes = _resolver_caminho_foto(s.get("link_foto_antes", ""))
        foto_depois = _resolver_caminho_foto(s.get("link_foto_depois", ""))
        if not foto_antes and not foto_depois:
            continue

        modelo_pasta = _slug_arquivo(_identificar_placa(s), 20, sep="-").upper()
        local_pasta = _nome_base_pasta_zip(s)
        chave_local = f"{modelo_pasta}/{local_pasta}"

        # Se houver mais de uma placa do mesmo modelo na mesma rua no dia, desempata o local (-2, -3...)
        ocorrencia = nomes_usados.get(chave_local, 0) + 1
        nomes_usados[chave_local] = ocorrencia
        prefixo_pasta = chave_local if ocorrencia == 1 else f"{chave_local}-{ocorrencia}"

        entradas: list[tuple[str, Path]] = []
        bytes_grupo = 0
        if foto_antes:
            ext_a = foto_antes.suffix.lower() or ".jpg"
            entradas.append((f"{prefixo_pasta}/antes/foto{ext_a}", foto_antes))
            bytes_grupo += foto_antes.stat().st_size
        if foto_depois:
            ext_d = foto_depois.suffix.lower() or ".jpg"
            entradas.append((f"{prefixo_pasta}/depois/foto{ext_d}", foto_depois))
            bytes_grupo += foto_depois.stat().st_size

        grupos_implantacao.append((entradas, bytes_grupo))

    if not grupos_implantacao:
        return []

    lotes_zip: list[list[tuple[str, Path]]] = []
    lote_atual: list[tuple[str, Path]] = []
    acumulado = 0

    for entradas, tamanho in grupos_implantacao:
        if lote_atual and (acumulado + tamanho > max_bytes):
            lotes_zip.append(lote_atual)
            lote_atual = []
            acumulado = 0
        lote_atual.extend(entradas)
        acumulado += tamanho
    if lote_atual:
        lotes_zip.append(lote_atual)

    data_limpa = str(resumo.get("data_referencia", "hoje")).replace("/", "-")
    enc_limpo = _slug_arquivo(resumo.get("encarregado", "equipe"), 20)
    total = len(lotes_zip)

    arquivos_zip: list[tuple[bytes, str]] = []
    for i, entradas_lote in enumerate(lotes_zip, start=1):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_STORED) as zf:
            for arcname, caminho in entradas_lote:
                try:
                    zf.write(caminho, arcname=arcname)
                except OSError:
                    continue
        sufixo = f"_parte{i}" if total > 1 else ""
        nome_zip = f"Implantacoes_{data_limpa}_{enc_limpo}{sufixo}.zip"
        arquivos_zip.append((buf.getvalue(), nome_zip))

    return arquivos_zip


def gerar_pdf_relatorio(resumo: dict) -> tuple[bytes, str]:
    return pdf_relatorio.gerar_pdf(resumo)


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
        "servicos_brutos": servicos,
        "itens_pdf_fotos": _montar_itens_pdf_fotos(servicos),
        "anexos_fotos": _coletar_anexos_fotos(servicos),
    }


def formatar_mensagem(resumo: dict) -> str:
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


def _montar_mensagens_email(
    resumo: dict,
    texto: str,
    pdf_bytes: bytes | None = None,
    pdf_nome: str | None = None,
) -> list[EmailMessage]:
    max_bytes = max(1, config.SMTP_MAX_MB) * 1024 * 1024

    if pdf_bytes is None or not pdf_nome:
        pdf_bytes, pdf_nome = gerar_pdf_relatorio(resumo)

    zips_imp = gerar_zips_implantacoes(resumo.get("servicos_brutos", []), resumo, max_bytes)
    fotos = resumo.get("anexos_fotos", [])

    fila_anexos: list[tuple[bytes | Path, str, str, str, int]] = [
        (pdf_bytes, "application", "pdf", pdf_nome, len(pdf_bytes))
    ]
    for z_bytes, z_nome in zips_imp:
        fila_anexos.append((z_bytes, "application", "zip", z_nome, len(z_bytes)))

    for caminho, nome_foto in fotos:
        try:
            tam = caminho.stat().st_size
        except OSError:
            continue
        fila_anexos.append((caminho, "image", "jpeg", nome_foto, tam))

    lotes: list[list[tuple[bytes | Path, str, str, str]]] = []
    atual: list[tuple[bytes | Path, str, str, str]] = []
    bytes_atual = 0
    for origem, mtype, stype, fname, tam in fila_anexos:
        if atual and (bytes_atual + tam > max_bytes):
            lotes.append(atual)
            atual = []
            bytes_atual = 0
        atual.append((origem, mtype, stype, fname))
        bytes_atual += tam
    if atual or not lotes:
        lotes.append(atual)

    total_partes = len(lotes)
    assunto_base = f"Relatório Sinalização - {resumo['data_referencia']} - {resumo['encarregado']}"
    mensagens: list[EmailMessage] = []

    for indice, lote in enumerate(lotes, start=1):
        msg = EmailMessage()
        sufixo = f" (Parte {indice}/{total_partes})" if total_partes > 1 else ""
        msg["Subject"] = f"{assunto_base}{sufixo}"
        msg["From"] = config.SMTP_USER
        msg["To"] = ", ".join(config.RELATORIO_EMAIL_DESTINO)

        if indice == 1:
            notas = ["", f"📄 Relatório em PDF (com registro fotográfico): {pdf_nome}"]
            if zips_imp:
                notas.append(f"🗂️ Pacote .zip de implantações anexado ({len(zips_imp)} arquivo(s))")
            if fotos:
                notas.append(f"📎 Fotos originais anexadas: {len(fotos)}")
            if total_partes > 1:
                notas.append(f"⚠️ Anexos divididos em {total_partes} e-mails por limite de tamanho.")
            msg.set_content(texto + "\n" + "\n".join(notas))
        else:
            msg.set_content(
                f"Continuação dos anexos do relatório diário de {resumo['encarregado']} "
                f"({resumo['data_referencia']}) — Parte {indice}/{total_partes}."
            )

        for origem, mtype, stype, fname in lote:
            if isinstance(origem, Path):
                try:
                    conteudo = origem.read_bytes()
                except OSError:
                    continue
                mime_real = detectar_mime(conteudo) or "image/jpeg"
                mtype, _, stype = mime_real.partition("/")
            else:
                conteudo = origem

            msg.add_attachment(conteudo, maintype=mtype, subtype=stype or "octet-stream", filename=fname)

        mensagens.append(msg)

    return mensagens


def enviar_email(
    resumo: dict,
    texto: str,
    pdf_bytes: bytes | None = None,
    pdf_nome: str | None = None,
):
    if not email_configurado():
        return

    mensagens = _montar_mensagens_email(resumo, texto, pdf_bytes=pdf_bytes, pdf_nome=pdf_nome)
    if config.SMTP_PORT == 465:
        with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=90) as srv:
            srv.login(config.SMTP_USER, config.SMTP_PASS)
            for msg in mensagens:
                srv.send_message(msg)
    else:
        with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=90) as srv:
            srv.starttls()
            srv.login(config.SMTP_USER, config.SMTP_PASS)
            for msg in mensagens:
                srv.send_message(msg)
