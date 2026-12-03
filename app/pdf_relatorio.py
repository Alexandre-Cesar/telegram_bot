"""Gera o arquivo PDF do Relatório Diário de Sinalização com Registro Fotográfico."""
import io
import re
import unicodedata
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos
from PIL import Image, ImageOps


def _pdf_txt(texto) -> str:
    """Normaliza caracteres fora do Latin-1 para nunca quebrar a fonte padrão do PDF."""
    if texto is None:
        return "-"
    s = str(texto)
    trocas = {
        "—": "-",
        "–": "-",
        "•": "-",
        "“": '"',
        "”": '"',
        "‘": "'",
        "’": "'",
    }
    for orig, dest in trocas.items():
        s = s.replace(orig, dest)
    return s.encode("latin-1", "replace").decode("latin-1")


def _slug_nome(texto: str, limite: int = 25) -> str:
    sem_acento = unicodedata.normalize("NFKD", str(texto)).encode("ascii", "ignore").decode("ascii")
    limpo = re.sub(r"[^A-Za-z0-9]+", "_", sem_acento).strip("_")
    return limpo[:limite] or "equipe"


def _fmt_num(valor: float) -> str:
    arredondado = round(valor, 2)
    if arredondado.is_integer():
        return str(int(arredondado))
    return f"{arredondado:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _otimizar_imagem_pdf(caminho: Path, max_lado: int = 900) -> tuple[io.BytesIO, int, int] | None:
    """Corrige rotação EXIF do celular e comprime a foto em memória para manter o PDF leve."""
    try:
        with Image.open(caminho) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((max_lado, max_lado), Image.Resampling.LANCZOS)
            largura, altura = img.size
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=72, optimize=True)
            buf.seek(0)
            return buf, largura, altura
    except Exception:  # noqa: BLE001
        return None


def _desenhar_quadro_foto(pdf: FPDF, x: float, y: float, w: float, h: float, rotulo: str, caminho: Path | None):
    """Desenha uma moldura 'ANTES' ou 'DEPOIS' centralizando a foto sem distorcer a proporção."""
    pdf.set_fill_color(232, 237, 244)
    pdf.set_draw_color(205, 212, 222)
    pdf.rect(x, y, w, 6, style="DF")
    pdf.set_xy(x, y + 1)
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(35, 45, 65)
    pdf.cell(w, 4, _pdf_txt(rotulo), align="C")

    y_box = y + 6
    h_box = h - 6
    pdf.set_fill_color(250, 251, 253)
    pdf.rect(x, y_box, w, h_box, style="DF")

    dados_img = _otimizar_imagem_pdf(caminho) if caminho else None
    if not dados_img:
        pdf.set_xy(x, y_box + (h_box / 2) - 3)
        pdf.set_font("Helvetica", "I", 8.5)
        pdf.set_text_color(150, 155, 165)
        pdf.cell(w, 6, _pdf_txt("Sem foto registrada"), align="C")
        return

    buf, img_w, img_h = dados_img
    margem = 2.0
    max_w = w - (2 * margem)
    max_h = h_box - (2 * margem)
    escala = min(max_w / img_w, max_h / img_h)
    draw_w = img_w * escala
    draw_h = img_h * escala
    pos_x = x + (w - draw_w) / 2
    pos_y = y_box + (h_box - draw_h) / 2
    pdf.image(buf, x=pos_x, y=pos_y, w=draw_w, h=draw_h)


class _RelatorioPDF(FPDF):
    def footer(self):
        self.set_y(-13)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(130, 130, 130)
        self.cell(0, 8, _pdf_txt(f"Página {self.page_no()}/{{nb}}"), align="C")


def gerar_pdf(resumo: dict) -> tuple[bytes, str]:
    """Recebe o dicionário consolidado do dia e devolve (pdf_bytes, nome_arquivo)."""
    pdf = _RelatorioPDF(orientation="P", unit="mm", format="A4")
    pdf.alias_nb_pages()
    pdf.set_margins(14, 14, 14)
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()

    # --- Cabeçalho ---
    pdf.set_fill_color(24, 49, 83)
    pdf.rect(14, 14, 182, 22, style="F")
    pdf.set_xy(18, 17)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 13)
    titulo = "RELATÓRIO DIÁRIO DE SINALIZAÇÃO VIÁRIA"
    if resumo.get("modo_envio") == "automatico_21h":
        titulo += " (AUTO 21H)"
    pdf.cell(174, 7, _pdf_txt(titulo), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.set_x(18)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(210, 222, 238)
    subtitulo = f"Data de referência: {resumo.get('data_referencia', '-')}   |   Emitido em: {resumo.get('enviado_em', '-')}"
    pdf.cell(174, 6, _pdf_txt(subtitulo), new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    # --- Bloco de Identificação da Equipe ---
    pdf.set_y(40)
    pdf.set_fill_color(245, 247, 250)
    pdf.set_draw_color(215, 220, 228)
    pdf.rect(14, 40, 182, 24, style="DF")

    campos = [
        ("Encarregado:", resumo.get("encarregado", "-")),
        ("Veículo:", resumo.get("veiculo", "-")),
        ("Ajudantes:", resumo.get("ajudantes", "-")),
        ("Total de registros:", f"{resumo.get('total_servicos', 0)} serviço(s)"),
    ]
    pdf.set_xy(17, 42.5)
    for rotulo, valor in campos:
        pdf.set_x(17)
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(50, 60, 75)
        pdf.cell(35, 5, _pdf_txt(rotulo))
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(20, 25, 35)
        pdf.cell(140, 5, _pdf_txt(valor)[:95], new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    # --- Cards de Resumo (KPIs) ---
    y_kpi = 69
    soma_m2 = sum(m2 for _, m2 in resumo.get("materiais_m2", []))
    txt_outros = str(resumo.get("outros_servicos", 0))
    if soma_m2 > 0:
        txt_outros += f" ({_fmt_num(soma_m2)} m²)"

    cards = [
        ("IMPLANTAÇÕES", str(resumo.get("implantacoes", 0)), (34, 139, 87)),
        ("SUBSTITUIÇÕES", str(resumo.get("substituicoes", 0)), (37, 99, 235)),
        ("REMOÇÕES", str(resumo.get("remocoes", 0)), (210, 55, 55)),
        ("HORIZ. / OUTROS", txt_outros, (100, 116, 139)),
    ]
    largura_card = 43.25
    gap = 3.0
    for i, (rotulo, valor, cor) in enumerate(cards):
        x = 14 + i * (largura_card + gap)
        pdf.set_fill_color(*cor)
        pdf.rect(x, y_kpi, largura_card, 3, style="F")
        pdf.set_fill_color(249, 250, 252)
        pdf.set_draw_color(220, 225, 232)
        pdf.rect(x, y_kpi + 3, largura_card, 17, style="DF")

        pdf.set_xy(x, y_kpi + 5)
        pdf.set_font("Helvetica", "B", 7.5)
        pdf.set_text_color(95, 105, 120)
        pdf.cell(largura_card, 4, _pdf_txt(rotulo), align="C")

        pdf.set_xy(x, y_kpi + 10.5)
        pdf.set_font("Helvetica", "B", 12)
        pdf.set_text_color(20, 25, 35)
        pdf.cell(largura_card, 7, _pdf_txt(valor), align="C")

    pdf.set_y(y_kpi + 26)

    # --- Tabela 1: Sinalização Vertical ---
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.set_text_color(24, 49, 83)
    pdf.cell(182, 7, _pdf_txt("1. Detalhamento de Placas (Sinalização Vertical)"),
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.set_fill_color(232, 237, 244)
    pdf.set_draw_color(205, 212, 222)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(30, 40, 55)
    pdf.cell(55, 7, _pdf_txt("  Serviço"), border=1, fill=True)
    pdf.cell(92, 7, _pdf_txt("  Modelo / Categoria"), border=1, fill=True)
    pdf.cell(35, 7, _pdf_txt("Quantidade"), border=1, fill=True, align="C",
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.set_font("Helvetica", "", 9)
    quebra = resumo.get("quebra_por_acao", {})
    zebra = False
    for acao in ("Implantação", "Substituição", "Remoção"):
        itens = quebra.get(acao, [])
        if not itens:
            pdf.set_fill_color(250, 251, 253) if zebra else pdf.set_fill_color(255, 255, 255)
            pdf.set_text_color(120, 125, 135)
            pdf.cell(55, 6.5, _pdf_txt(f"  {acao}"), border=1, fill=True)
            pdf.cell(92, 6.5, _pdf_txt("  -"), border=1, fill=True)
            pdf.cell(35, 6.5, "0", border=1, fill=True, align="C",
                     new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            zebra = not zebra
            continue

        for placa, qtd in itens:
            pdf.set_fill_color(247, 249, 252) if zebra else pdf.set_fill_color(255, 255, 255)
            pdf.set_text_color(25, 30, 40)
            pdf.cell(55, 6.5, _pdf_txt(f"  {acao}"), border=1, fill=True)
            pdf.cell(92, 6.5, _pdf_txt(f"  {placa}"), border=1, fill=True)
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(35, 6.5, str(qtd), border=1, fill=True, align="C",
                     new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font("Helvetica", "", 9)
            zebra = not zebra

    pdf.ln(5)

    # --- Tabela 2: Sinalização Horizontal / Outros ---
    materiais_m2 = resumo.get("materiais_m2", [])
    tem_outros = resumo.get("outros_servicos", 0) > 0 or bool(materiais_m2)
    if tem_outros:
        pdf.set_font("Helvetica", "B", 10.5)
        pdf.set_text_color(24, 49, 83)
        pdf.cell(182, 7, _pdf_txt("2. Sinalização Horizontal / Outros por Material"),
                 new_x=XPos.LMARGIN, new_y=YPos.NEXT)

        pdf.set_fill_color(232, 237, 244)
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_text_color(30, 40, 55)
        pdf.cell(132, 7, _pdf_txt("  Material Utilizado"), border=1, fill=True)
        pdf.cell(50, 7, _pdf_txt("Metragem (m²)"), border=1, fill=True, align="C",
                 new_x=XPos.LMARGIN, new_y=YPos.NEXT)

        pdf.set_font("Helvetica", "", 9)
        for idx, (material, m2) in enumerate(materiais_m2):
            pdf.set_fill_color(247, 249, 252) if idx % 2 else pdf.set_fill_color(255, 255, 255)
            pdf.set_text_color(25, 30, 40)
            pdf.cell(132, 6.5, _pdf_txt(f"  {material}"), border=1, fill=True)
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(50, 6.5, _pdf_txt(f"{_fmt_num(m2)} m²"), border=1, fill=True, align="C",
                     new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            pdf.set_font("Helvetica", "", 9)
        pdf.ln(5)

    # --- Locais Atendidos ---
    prox_secao = 3 if tem_outros else 2
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.set_text_color(24, 49, 83)
    locais = resumo.get("lista_locais", [])
    pdf.cell(182, 7, _pdf_txt(f"{prox_secao}. Locais Atendidos ({len(locais)})"),
             new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(30, 35, 45)
    if not locais:
        pdf.cell(182, 6, _pdf_txt("  - Não informado"), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    else:
        for i, loc in enumerate(locais, start=1):
            pdf.multi_cell(182, 5.5, _pdf_txt(f"  {i}. {loc}"),
                           new_x=XPos.LMARGIN, new_y=YPos.NEXT)

    # --- Registro Fotográfico (Antes e Depois lado a lado) ---
    itens_foto = resumo.get("itens_pdf_fotos", [])
    if itens_foto:
        pdf.add_page()
        secao_fotos = prox_secao + 1
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(24, 49, 83)
        pdf.cell(182, 8, _pdf_txt(f"{secao_fotos}. Registro Fotográfico dos Serviços ({len(itens_foto)})"),
                 new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(2)

        altura_bloco = 112.0  # Cabe exatamente 2 serviços completos por página A4

        for item in itens_foto:
            if pdf.get_y() + altura_bloco > 278:
                pdf.add_page()

            y_ini = pdf.get_y()
            pdf.set_draw_color(205, 212, 222)
            pdf.set_fill_color(255, 255, 255)
            pdf.rect(14, y_ini, 182, altura_bloco, style="DF")

            # Faixa superior de identificação do serviço
            pdf.set_fill_color(24, 49, 83)
            pdf.rect(14, y_ini, 182, 7.5, style="F")
            pdf.set_xy(17, y_ini + 1.2)
            pdf.set_font("Helvetica", "B", 9)
            pdf.set_text_color(255, 255, 255)
            pdf.cell(135, 5, _pdf_txt(f"#{item['numero']:03d} - {item['titulo']}")[:78])
            pdf.set_font("Helvetica", "", 8.5)
            pdf.cell(41, 5, _pdf_txt(item["horario"]), align="R")

            # Endereço, coordenadas e texto da placa
            pdf.set_xy(17, y_ini + 9)
            pdf.set_font("Helvetica", "", 8.5)
            pdf.set_text_color(40, 45, 55)
            pdf.cell(176, 4.5, _pdf_txt(f"Local: {item['local']}")[:105], new_x=XPos.LMARGIN, new_y=YPos.NEXT)

            pdf.set_x(17)
            pdf.set_text_color(85, 95, 110)
            pdf.cell(176, 4.5, _pdf_txt(item["detalhe_extra"])[:105], new_x=XPos.LMARGIN, new_y=YPos.NEXT)

            # Fotos Antes e Depois lado a lado
            y_fotos = y_ini + 20
            largura_foto = 86.5
            altura_foto = 89.0
            _desenhar_quadro_foto(pdf, 17, y_fotos, largura_foto, altura_foto, "ANTES", item["foto_antes"])
            _desenhar_quadro_foto(pdf, 106.5, y_fotos, largura_foto, altura_foto, "DEPOIS", item["foto_depois"])

            pdf.set_y(y_ini + altura_bloco + 5)

    data_limpa = str(resumo.get("data_referencia", "hoje")).replace("/", "-")
    enc_limpo = _slug_nome(resumo.get("encarregado", "equipe"))
    nome_arquivo = f"Relatorio_Sinalizacao_{data_limpa}_{enc_limpo}.pdf"
    return bytes(pdf.output()), nome_arquivo