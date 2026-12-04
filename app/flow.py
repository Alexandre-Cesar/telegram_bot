"""Máquina de estados da conversa (não depende do Telegram).

Fluxo de cadastro de serviço:
AGUARDANDO_FOTO -> (foto) -> ROTULO -> FOTO_EXTRA -> ACAO_INICIAL
                -> (IA lê 'antes' na Remoção ou 'depois' na Implantação/Substituição)
                -> [LOCAL] -> [CATEGORIA -> [MODELO]]
                -> [TIPO_NAO_PLACA -> TAMANHO -> MATERIAL]
                -> CONFIRMA -> salva no registros.csv

Fluxo de envio do relatório diário (/relatorio ou botão):
AGUARDANDO_FOTO -> REL_ENCARREGADO -> REL_VEICULO -> REL_AJUDANTES -> REL_CONFIRMA (PDF)
"""
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from . import armazenamento, catalogo, config, equipe, extractor, frota, metadados, relatorio, seguranca, state


TIPO_HORIZONTAL = "Sinal horizontal (chão)"
TIPO_VERTICAL = "Sinal vertical (placa)"
TIPO_OUTRO = "Outro"
TIPOS_NAO_PLACA = [TIPO_HORIZONTAL, TIPO_OUTRO]

ACOES_SERVICO = list(relatorio.ACOES_PLACA)
OPCAO_NAO_PLACA = "Horizontal / Outro"

CATEGORIAS = ["Endereçamento", "Sinalização de trânsito"]
ENDERECAMENTO = CATEGORIAS[0]
TRANSITO = CATEGORIAS[1]
SERIES_PLACA = {"B": 6, "S": 5, "L": 5, "T": 1}
MODELOS_PLACA = [f"{serie}{n}" for serie, ate in SERIES_PLACA.items() for n in range(1, ate + 1)]
ROTULOS = {"Antes": "antes", "Depois": "depois"}
PULAR = "Pular"
CONFIRMAR = "✅ Confirmar"
CORRIGIR_PLACA = "✏️ Corrigir placa"
DESCARTAR = "❌ Descartar"

BTN_RELATORIO = "📋 Enviar relatório do dia"
SEM_AJUDANTES = "Sem ajudantes"
CONCLUIR_AJUDANTES = "➡️ Concluir seleção"
ENVIAR_RELATORIO = "📤 Enviar relatório"
CANCELAR_RELATORIO = "❌ Cancelar envio"

TZ = ZoneInfo("America/Sao_Paulo")
_CONFIANCA = {"baixa": 0, "media": 1, "alta": 2}
_RE_PLACA_TRANSITO = re.compile(r"^[RAIS]-\d{1,3}[A-Z]?$")

_PENDENTES: dict[str, dict[str, tuple[bytes, str]]] = {}


@dataclass
class Reply:
    text: str
    buttons: list[str] | list[list[str]] | None = None
    pdf_bytes: bytes | None = None
    pdf_filename: str | None = None
    supervisor_pdf_bytes: bytes | None = None
    supervisor_pdf_filename: str | None = None
    supervisor_caption: str | None = None


# ---------- mensagens ----------
def _pergunta_acao_inicial() -> Reply:
    botoes = [[a] for a in ACOES_SERVICO] + [[OPCAO_NAO_PLACA]]
    return Reply(
        "Qual serviço foi realizado?\n"
        "• Implantação (antes sem placa -> depois com)\n"
        "• Substituição (antes placa antiga -> depois nova)\n"
        "• Remoção (antes com placa -> depois sem)\n"
        "• Horizontal / Outro (pintura no chão ou outro serviço)",
        botoes,
    )


def _pergunta_tipo_nao_placa() -> Reply:
    return Reply("É pintura horizontal no chão ou outro serviço?", TIPOS_NAO_PLACA)


def _pergunta_categoria() -> Reply:
    return Reply("É placa de endereçamento ou de sinalização de trânsito?", CATEGORIAS)


def _pergunta_modelo() -> Reply:
    linhas = [[m for m in MODELOS_PLACA if m.startswith(serie)] for serie in SERIES_PLACA]
    return Reply("Qual o tipo da placa de endereçamento?", linhas)


def _pergunta_tamanho() -> Reply:
    return Reply("Qual o tamanho em m²? (ex: 12,5)")


def _pergunta_material() -> Reply:
    return Reply("Qual o material utilizado? (ex: tinta acrílica, termoplástico, placa ACM)")


def _pergunta_rotulo() -> Reply:
    return Reply("Essa foto é do antes ou do depois?", list(ROTULOS))


def _botao_relatorio_se_tiver_servicos(uid: str) -> list[str] | None:
    if relatorio.listar_servicos_usuario_hoje(uid) and not relatorio.ja_enviou_hoje(uid):
        return [BTN_RELATORIO]
    return None


def _pergunta_encarregado(qtd: int) -> Reply:
    lista = equipe.listar_encarregados()
    if lista:
        linhas = [[nome] for nome in lista]
        return Reply(
            f"Foram encontrados {qtd} serviço(s) registrados hoje neste aparelho.\n\n"
            "Selecione o encarregado responsável na lista (ou digite o nome):",
            linhas,
        )
    return Reply(
        f"Foram encontrados {qtd} serviço(s) registrados hoje neste aparelho.\n\n"
        "Qual o nome do encarregado responsável?"
    )

def _pergunta_veiculo(encarregado: str) -> Reply:
    lista = frota.listar_veiculos()
    if lista:
        linhas = [[v] for v in lista]
        return Reply(
            f"Encarregado: {encarregado}\n\n"
            "Selecione o veículo utilizado hoje na lista (ou digite outro veículo/placa):",
            linhas,
        )
    return Reply(f"Encarregado: {encarregado}\nQual veículo foi utilizado hoje? (ex: Strada - ABC-1234)")


def _pergunta_ajudantes(selecionados: list[str]) -> Reply:
    cadastrados = equipe.listar_ajudantes()
    if not cadastrados:
        return Reply("Quais são os ajudantes de hoje? (digite os nomes ou toque em Sem ajudantes)", [SEM_AJUDANTES])

    linhas = []
    for nome in cadastrados:
        marcado = f"✅ {nome}" if nome in selecionados else nome
        linhas.append([marcado])

    if selecionados:
        linhas.append([CONCLUIR_AJUDANTES])
        resumo_sel = ", ".join(selecionados)
        texto = (
            f"Ajudantes selecionados: {resumo_sel}\n\n"
            "Toque em mais nomes para adicionar/remover, digite outro nome, "
            f"ou toque em '{CONCLUIR_AJUDANTES}':"
        )
    else:
        linhas.append([SEM_AJUDANTES])
        texto = "Selecione os ajudantes que participaram hoje (pode marcar mais de um) ou digite o nome:"

    return Reply(texto, linhas)


def _texto_local(rua, bairro, lat, lon) -> str:
    partes = [p for p in (rua, bairro) if p]
    if lat is not None and lon is not None:
        partes.append(f"({lat}, {lon})")
    return " - ".join(partes) or "?"


def _descricao_fotos(fotos: dict) -> str:
    if "antes" in fotos and "depois" in fotos:
        return "antes e depois"
    return "só depois" if "depois" in fotos else "só antes"


def _resumo(d: dict) -> str:
    acao = f"Serviço: {d['acao_servico']}\n" if d.get("acao_servico") else ""
    vertical = ""
    if d.get("categoria_vertical"):
        vertical = f"Categoria: {d['categoria_vertical']}"
        if d.get("modelo_placa"):
            sufixo_auto = " (lido da foto)" if d.get("placa_automatica") else ""
            vertical += f" | Modelo: {d['modelo_placa']}{sufixo_auto}"
        vertical += "\n"
    dizeres = f"Texto da placa: {d['texto_placa']}\n" if d.get("texto_placa") else ""

    padrao = d.get("do_catalogo", [])
    if d.get("tamanho_m2") is None:
        tamanho = "sem metragem (placa de formato padrão)"
    else:
        tamanho = f"{d['tamanho_m2']} m²" + (" (padrão)" if "tamanho" in padrao else "")

    if not d.get("material"):
        material = "sem material (placa de formato padrão)"
    else:
        material = d["material"] + (" (padrão)" if "material" in padrao else "")
    return (
        f"Tipo: {d.get('tipo_sinal')}{' (lido da foto)' if d.get('tipo_automatico') else ''}\n"
        f"{acao}"
        f"{vertical}"
        f"{dizeres}"
        f"Rua: {d.get('rua') or '-'} | Bairro: {d.get('bairro') or '-'}\n"
        f"Tamanho: {tamanho}\n"
        f"Material: {material}\n"
        f"Fotos: {_descricao_fotos(d.get('fotos_enviadas', {}))}"
    )


def _pergunta_confirma(d: dict) -> list[Reply]:
    if d.get("tipo_sinal") == TIPO_VERTICAL:
        botoes = [[CONFIRMAR, CORRIGIR_PLACA], [DESCARTAR]]
    else:
        botoes = [CONFIRMAR, DESCARTAR]
    return [Reply(f"Confira o registro:\n\n{_resumo(d)}", botoes)]


# ---------- dados ----------
def _limpar_texto_placa(valor) -> str:
    if not isinstance(valor, str) or not valor.strip():
        return ""
    partes = [seguranca.limpar_texto(linha, 80) for linha in valor.splitlines()]
    partes = [p for p in partes if p]
    return " / ".join(partes)[:160]


def _normalizar_codigo_placa(codigo) -> tuple[str | None, str | None]:
    if not isinstance(codigo, str) or not codigo.strip():
        return None, None
    limpo = codigo.strip().upper().replace(" ", "")
    sem_hifen = limpo.replace("-", "")
    if sem_hifen in MODELOS_PLACA:
        return ENDERECAMENTO, sem_hifen
    if _RE_PLACA_TRANSITO.match(limpo):
        return TRANSITO, limpo
    if "TRANSITO" in limpo or "TRÂNSITO" in limpo:
        return TRANSITO, None
    return None, None

def _aplicar_metadados_nas_fotos(data: dict):
    """Garante coordenadas (OCR ou geocoding do endereço) e grava EXIF nas fotos antes e depois."""
    lat, lon = data.get("latitude"), data.get("longitude")
    if lat is None or lon is None:
        lat, lon = metadados.geocodificar_endereco(data.get("rua"), data.get("bairro"), data.get("cidade"))
        if lat is not None and lon is not None:
            data["latitude"], data["longitude"] = lat, lon

    for etapa, info in data.get("fotos_enviadas", {}).items():
        caminho = relatorio._resolver_caminho_foto(info.get("link", "") or info.get("id", ""))
        if not caminho:
            continue
        try:
            novo_caminho = metadados.gravar_exif_arquivo(
                caminho=caminho,
                latitude=lat,
                longitude=lon,
                data_hora_ia=data.get("data_hora_foto"),
                registrado_em=data.get("registrado_em"),
            )
            info["id"] = novo_caminho.name
            info["link"] = str(novo_caminho)
        except Exception as e:  # noqa: BLE001
            print(f"[EXIF] Erro ao gravar metadados na foto ({etapa}):", repr(e))

def _registro_final(data: dict) -> dict:
    fotos = data.get("fotos_enviadas", {})
    reg = dict(data)
    reg["fotos"] = _descricao_fotos(fotos)
    reg["padrao_catalogo"] = "+".join(data.get("do_catalogo", []))
    reg["link_foto_antes"] = fotos.get("antes", {}).get("link", "")
    reg["link_foto_depois"] = fotos.get("depois", {}).get("link", "")
    reg["tipo_automatico"] = "sim" if data.get("tipo_automatico") else "não"
    reg["texto_placa"] = data.get("texto_placa", "")
    return reg


def _mesclar_local(data: dict, loc: dict, ler_placa: bool = True):
    lat = seguranca.coordenada(loc.get("latitude"), -90, 90)
    lon = seguranca.coordenada(loc.get("longitude"), -180, 180)
    dh = seguranca.limpar_texto(loc.get("data_hora"), 40)
    if dh and not data.get("data_hora_foto"):
        data["data_hora_foto"] = dh
    if lat is None or lon is None:
        lat = lon = None
    for campo in ("rua", "bairro", "cidade"):
        valor = seguranca.limpar_texto(loc.get(campo))
        if valor and not data.get(campo):
            data[campo] = valor
    if lat is not None and data.get("latitude") is None:
        data["latitude"], data["longitude"] = lat, lon

    if ler_placa:
        cat_ia, mod_ia = _normalizar_codigo_placa(loc.get("codigo_catalogo"))
        if cat_ia and not data.get("categoria_detectada"):
            data["categoria_detectada"] = cat_ia
            if mod_ia:
                data["modelo_detectado"] = mod_ia
        texto_placa = _limpar_texto_placa(loc.get("texto_placa"))
        if texto_placa and not data.get("texto_placa"):
            data["texto_placa"] = texto_placa

    leitura = str(loc.get("orientacao") or "").strip().lower()
    if leitura == "horizontal" and not data.get("orientacao_foto"):
        data["orientacao_foto"] = "horizontal"

    conf = loc.get("confianca") if loc.get("confianca") in _CONFIANCA else "baixa"
    atual = data.get("confianca_extracao", "baixa")
    data["confianca_extracao"] = max(atual, conf, key=_CONFIANCA.get)


def _descartar_fotos(data: dict):
    fotos = list(data.get("fotos_enviadas", {}).values())
    if data.get("pendente"):
        fotos.append(data["pendente"])
    for foto in fotos:
        try:
            armazenamento.apagar_foto(foto["id"])
        except Exception as e:  # noqa: BLE001
            print("não consegui apagar a foto:", repr(e))


def _ler_fotos_conforme_acao(uid: str, data: dict):
    pendentes = _PENDENTES.pop(uid, {})
    if not pendentes:
        return

    eh_placa = data.get("tipo_sinal") == TIPO_VERTICAL
    acao = data.get("acao_servico")

    if eh_placa and acao == "Remoção":
        ordem = [("antes", True), ("depois", False)]
    elif eh_placa:
        ordem = [("depois", True), ("antes", False)]
    else:
        ordem = [("depois", False), ("antes", False)]

    chaves_presentes = [etapa for etapa, _ in ordem if etapa in pendentes]
    if not chaves_presentes:
        for _, (conteudo, mime) in pendentes.items():
            _mesclar_local(data, extractor.extrair_localizacao(conteudo, mime), ler_placa=eh_placa)
        return

    for etapa, pode_ler_placa in ordem:
        if etapa not in pendentes:
            continue
        conteudo, mime = pendentes[etapa]
        ler_placa_nesta = pode_ler_placa or (eh_placa and len(chaves_presentes) == 1)
        _mesclar_local(data, extractor.extrair_localizacao(conteudo, mime), ler_placa=ler_placa_nesta)

        if data.get("rua") or data.get("latitude") is not None:
            break


def _avancar(uid: str, data: dict) -> list[Reply]:
    data["do_catalogo"] = []
    padrao = catalogo.buscar(data.get("tipo_sinal"), data.get("categoria_vertical"), data.get("modelo_placa"))
    if data.get("tamanho_m2") is None and padrao["tamanho_m2"] is not None:
        data["tamanho_m2"] = padrao["tamanho_m2"]
        data["do_catalogo"].append("tamanho")
    if not data.get("material") and padrao["material"]:
        data["material"] = padrao["material"]
        data["do_catalogo"].append("material")

    placa = data.get("tipo_sinal") == TIPO_VERTICAL
    if not placa and data.get("tamanho_m2") is None:
        state.save(uid, "TAMANHO", data)
        return [_pergunta_tamanho()]
    if not placa and not data.get("material"):
        state.save(uid, "MATERIAL", data)
        return [_pergunta_material()]
    state.save(uid, "CONFIRMA", data)
    return _pergunta_confirma(data)


def _continuar_apos_local(uid: str, data: dict) -> list[Reply]:
    if data.get("tipo_sinal") == TIPO_VERTICAL:
        cat_auto = data.get("categoria_detectada")
        mod_auto = data.get("modelo_detectado")

        avisos = []
        if mod_auto:
            avisos.append(f"🪪 Placa reconhecida ({data['acao_servico'].lower()}): {mod_auto}")
        elif cat_auto:
            avisos.append(f"🪪 Categoria reconhecida: {cat_auto}")
        if data.get("texto_placa"):
            avisos.append(f"📝 Texto: {data['texto_placa']}")
        prefixo = [Reply("\n".join(avisos))] if avisos else []

        if cat_auto == ENDERECAMENTO and mod_auto in MODELOS_PLACA:
            data["categoria_vertical"] = ENDERECAMENTO
            data["modelo_placa"] = mod_auto
            data["placa_automatica"] = True
            return prefixo + _avancar(uid, data)

        if cat_auto == TRANSITO:
            data["categoria_vertical"] = TRANSITO
            if mod_auto:
                data["modelo_placa"] = mod_auto
                data["placa_automatica"] = True
            return prefixo + _avancar(uid, data)

        state.save(uid, "CATEGORIA", data)
        return prefixo + [_pergunta_categoria()]

    if data.get("orientacao_foto") == "horizontal":
        data["tipo_sinal"] = TIPO_HORIZONTAL
        data["tipo_automatico"] = True
        return [Reply(f"🔎 Identificado na foto: {TIPO_HORIZONTAL}")] + _avancar(uid, data)

    state.save(uid, "TIPO_NAO_PLACA", data)
    return [_pergunta_tipo_nao_placa()]


def _processar_apos_acao(uid: str, data: dict) -> list[Reply]:
    _ler_fotos_conforme_acao(uid, data)
    if not data.get("rua") and data.get("latitude") is None:
        state.save(uid, "LOCAL", data)
        return [Reply("Não consegui ler a localização nas fotos. Digite no formato: Rua X, Bairro Y")]
    local = _texto_local(data.get("rua"), data.get("bairro"), data.get("latitude"), data.get("longitude"))
    return [Reply(f"📍 Local lido: {local}")] + _continuar_apos_local(uid, data)


def _ir_para_previa_relatorio(uid: str, data: dict) -> list[Reply]:
    servicos_hoje = relatorio.listar_servicos_usuario_hoje(uid)
    if not servicos_hoje:
        state.reset(uid)
        return [Reply("Nenhum serviço encontrado na data de hoje.")]

    resumo = relatorio.consolidar(
        servicos_hoje,
        encarregado=data["encarregado"],
        veiculo=data["veiculo"],
        ajudantes=data["ajudantes"],
        modo_envio="manual",
    )
    pdf_bytes, pdf_nome = relatorio.gerar_pdf_relatorio(resumo)
    state.save(uid, "REL_CONFIRMA", data)
    return [Reply(
        "📄 Confira o PDF do relatório acima antes de enviar ao supervisor:",
        buttons=[ENVIAR_RELATORIO, CANCELAR_RELATORIO],
        pdf_bytes=pdf_bytes,
        pdf_filename=pdf_nome,
    )]


# ---------- relatório diário ----------
def iniciar_relatorio(user_id: int) -> list[Reply]:
    uid = str(user_id)
    s = state.get(uid)
    if s["step"] != "AGUARDANDO_FOTO":
        return [Reply("Você tem um registro em andamento. Conclua ou use /cancelar antes de gerar o relatório.")]

    servicos_hoje = relatorio.listar_servicos_usuario_hoje(uid)
    if not servicos_hoje:
        return [Reply("Você ainda não tem serviços registrados na data de hoje para gerar o relatório.")]

    state.save(uid, "REL_ENCARREGADO", {"qtd_servicos": len(servicos_hoje), "ajudantes_lista": []})
    return [_pergunta_encarregado(len(servicos_hoje))]


def fechar_relatorios_automaticos() -> list[tuple[bytes, str, str]]:
    """Chamado às 21h: devolve [(pdf_bytes, pdf_nome, legenda), ...] para envio aos supervisores."""
    todos_hoje = relatorio.listar_servicos_do_dia()
    ja_enviaram = relatorio.usuarios_com_relatorio_hoje()
    pdfs_supervisor: list[tuple[bytes, str, str]] = []

    for uid, servicos in todos_hoje.items():
        if uid in ja_enviaram:
            continue

        nome_telegram = servicos[0].get("usuario", uid)
        resumo = relatorio.consolidar(
            servicos,
            encarregado=f"{nome_telegram} (automático 21h)",
            veiculo="Não informado (fechamento automático 21h)",
            ajudantes="Não informado (fechamento automático 21h)",
            modo_envio="automatico_21h",
        )
        pdf_bytes, pdf_nome = relatorio.gerar_pdf_relatorio(resumo)
        texto_email = relatorio.formatar_mensagem(resumo)

        try:
            relatorio.salvar_historico_csv(resumo)
        except Exception as e:  # noqa: BLE001
            print("erro ao salvar CSV do relatório automático:", repr(e))
            continue
        try:
            relatorio.enviar_email(resumo, texto_email, pdf_bytes=pdf_bytes, pdf_nome=pdf_nome)
        except Exception as e:  # noqa: BLE001
            print("erro ao enviar e-mail do relatório automático:", repr(e))

        if state.get(uid)["step"].startswith("REL_"):
            state.reset(uid)

        legenda = (
            f"📋 Relatório Diário (Automático 21h)\n"
            f"👷 {resumo['encarregado']} | 📅 {resumo['data_referencia']}"
        )
        pdfs_supervisor.append((pdf_bytes, pdf_nome, legenda))

    return pdfs_supervisor


# ---------- entradas ----------
def cancelar(user_id: int) -> list[Reply]:
    uid = str(user_id)
    _PENDENTES.pop(uid, None)
    _descartar_fotos(state.get(uid)["data"])
    state.reset(uid)
    return [Reply("Cancelado. Envie uma nova foto quando quiser.", _botao_relatorio_se_tiver_servicos(uid))]


def receber_foto(user_id: int, nome: str, conteudo: bytes) -> list[Reply]:
    uid = str(user_id)
    s = state.get(uid)
    step, data = s["step"], s["data"]

    if step == "ROTULO":
        return [Reply("Antes de enviar outra foto, me diga: a foto anterior é do antes ou do depois?",
                      list(ROTULOS))]
    if step.startswith("REL_"):
        return [Reply("Você está preenchendo o relatório do dia. Responda à pergunta ou envie /cancelar.")]
    if step not in ("AGUARDANDO_FOTO", "FOTO_EXTRA"):
        return [Reply("Você tem um registro em andamento. Conclua, ou envie /cancelar para recomeçar.")]

    if len(conteudo) > config.MAX_FOTO_MB * 1024 * 1024:
        return [Reply(f"Arquivo muito grande (máximo {config.MAX_FOTO_MB} MB).")]
    mime = seguranca.detectar_mime(conteudo)
    if mime is None:
        return [Reply("Formato não suportado. Envie uma foto em JPG, PNG ou WEBP.")]

    ext = {"image/png": "png", "image/webp": "webp"}.get(mime, "jpg")
    arquivo = f"{datetime.now(TZ):%Y%m%d_%H%M%S}_{uid}_{uuid.uuid4().hex[:6]}.{ext}"
    foto = armazenamento.salvar_foto(conteudo, arquivo, mime)

    if step == "AGUARDANDO_FOTO":
        _PENDENTES[uid] = {"pendente": (conteudo, mime)}
        data = {"fotos_enviadas": {}, "pendente": foto,
                "usuario": seguranca.limpar_texto(f"{nome} ({uid})")}
        state.save(uid, "ROTULO", data)
        return [_pergunta_rotulo()]

    etapa_extra = data.pop("faltando")
    _PENDENTES.setdefault(uid, {})[etapa_extra] = (conteudo, mime)
    data["fotos_enviadas"][etapa_extra] = foto
    state.save(uid, "ACAO_INICIAL", data)
    return [_pergunta_acao_inicial()]


def receber_texto(user_id: int, texto: str) -> list[Reply]:
    uid = str(user_id)
    texto = texto.strip()
    s = state.get(uid)
    step, data = s["step"], s["data"]

    if step == "AGUARDANDO_FOTO":
        if texto == BTN_RELATORIO:
            return iniciar_relatorio(user_id)
        return [Reply(
            "Envie a foto do serviço (antes ou depois) com a localização na imagem para começar.",
            _botao_relatorio_se_tiver_servicos(uid),
        )]

    # --- Etapas do Relatório Diário ---
    if step == "REL_ENCARREGADO":
        encarregado = seguranca.limpar_texto(texto, 60)
        if not encarregado:
            return [_pergunta_encarregado(data.get("qtd_servicos", 0))]
        data["encarregado"] = encarregado
        state.save(uid, "REL_VEICULO", data)
        return [_pergunta_veiculo(encarregado)]

    if step == "REL_VEICULO":
        veiculo = seguranca.limpar_texto(texto, 80)
        if not veiculo:
            return [_pergunta_veiculo(data.get("encarregado", "-"))]
        data["veiculo"] = veiculo
        data["ajudantes_lista"] = []
        state.save(uid, "REL_AJUDANTES", data)
        return [_pergunta_ajudantes([])]

    if step == "REL_AJUDANTES":
        selecionados: list[str] = data.setdefault("ajudantes_lista", [])
        cadastrados = equipe.listar_ajudantes()

        if texto == SEM_AJUDANTES:
            data["ajudantes"] = SEM_AJUDANTES
            return _ir_para_previa_relatorio(uid, data)

        if texto == CONCLUIR_AJUDANTES:
            if not selecionados:
                return [_pergunta_ajudantes(selecionados)]
            data["ajudantes"] = ", ".join(selecionados)
            return _ir_para_previa_relatorio(uid, data)

        if not cadastrados:
            ajudantes_txt = seguranca.limpar_texto(texto, 120)
            if not ajudantes_txt:
                return [_pergunta_ajudantes([])]
            data["ajudantes"] = ajudantes_txt
            return _ir_para_previa_relatorio(uid, data)

        nome_limpo = seguranca.limpar_texto(texto.removeprefix("✅ ").strip(), 60)
        if not nome_limpo:
            return [_pergunta_ajudantes(selecionados)]

        if nome_limpo in selecionados:
            selecionados.remove(nome_limpo)
        else:
            selecionados.append(nome_limpo)

        state.save(uid, "REL_AJUDANTES", data)
        return [_pergunta_ajudantes(selecionados)]

    if step == "REL_CONFIRMA":
        if texto == CANCELAR_RELATORIO:
            state.reset(uid)
            return [Reply("Envio do relatório cancelado. Seus registros do dia continuam salvos.",
                          _botao_relatorio_se_tiver_servicos(uid))]
        if texto != ENVIAR_RELATORIO:
            return [Reply("Toque em Enviar relatório ou Cancelar envio.", [ENVIAR_RELATORIO, CANCELAR_RELATORIO])]

        servicos_hoje = relatorio.listar_servicos_usuario_hoje(uid)
        if not servicos_hoje:
            state.reset(uid)
            return [Reply("Nenhum serviço encontrado hoje.")]

        resumo = relatorio.consolidar(
            servicos_hoje,
            encarregado=data["encarregado"],
            veiculo=data["veiculo"],
            ajudantes=data["ajudantes"],
            modo_envio="manual",
        )
        pdf_bytes, pdf_nome = relatorio.gerar_pdf_relatorio(resumo)
        texto_email = relatorio.formatar_mensagem(resumo)

        try:
            relatorio.salvar_historico_csv(resumo)
        except PermissionError:
            return [Reply(
                "Não consegui gravar em relatorios.csv (se ele estiver aberto no Excel, feche-o e tente novamente).",
                [ENVIAR_RELATORIO, CANCELAR_RELATORIO],
            )]

        aviso_email = ""
        if relatorio.email_configurado():
            try:
                relatorio.enviar_email(resumo, texto_email, pdf_bytes=pdf_bytes, pdf_nome=pdf_nome)
                aviso_email = " (e enviado por e-mail)"
            except Exception as e:  # noqa: BLE001
                print("falha ao enviar e-mail do relatório:", repr(e))
                aviso_email = " (falha no e-mail)"

        legenda_sup = (
            f"📋 Relatório Diário de Sinalização\n"
            f"👷 {resumo['encarregado']} | 🚚 {resumo['veiculo']} | 📅 {resumo['data_referencia']}"
        )
        state.reset(uid)
        return [Reply(
            f"✅ Relatório em PDF enviado com sucesso{aviso_email}!\nBom descanso!",
            supervisor_pdf_bytes=pdf_bytes,
            supervisor_pdf_filename=pdf_nome,
            supervisor_caption=legenda_sup,
        )]

    # --- Etapas do Cadastro de Placa/Serviço ---
    if step == "ROTULO":
        rotulo = ROTULOS.get(texto)
        if not rotulo:
            return [_pergunta_rotulo()]
        if uid in _PENDENTES and "pendente" in _PENDENTES[uid]:
            _PENDENTES[uid][rotulo] = _PENDENTES[uid].pop("pendente")
        data["fotos_enviadas"][rotulo] = data.pop("pendente")
        data["faltando"] = "depois" if rotulo == "antes" else "antes"
        state.save(uid, "FOTO_EXTRA", data)
        return [Reply(f"Tem a foto do {data['faltando']}? Envie agora ou toque em Pular.", [PULAR])]

    if step == "FOTO_EXTRA":
        if texto == PULAR:
            data.pop("faltando", None)
            state.save(uid, "ACAO_INICIAL", data)
            return [_pergunta_acao_inicial()]
        return [Reply(f"Envie a foto do {data['faltando']} ou toque em Pular.", [PULAR])]

    if step == "ACAO_INICIAL":
        if texto in ACOES_SERVICO:
            data["tipo_sinal"] = TIPO_VERTICAL
            data["acao_servico"] = texto
            return _processar_apos_acao(uid, data)
        if texto == OPCAO_NAO_PLACA:
            return _processar_apos_acao(uid, data)
        return [_pergunta_acao_inicial()]

    if step == "LOCAL":
        rua, _, bairro = texto.partition(",")
        rua, bairro = seguranca.limpar_texto(rua), seguranca.limpar_texto(bairro)
        if not rua:
            return [Reply("Não entendi. Digite no formato: Rua X, Bairro Y")]
        data.update(rua=rua, bairro=bairro)
        return _continuar_apos_local(uid, data)

    if step == "TIPO_NAO_PLACA":
        if texto not in TIPOS_NAO_PLACA:
            return [_pergunta_tipo_nao_placa()]
        data["tipo_sinal"] = texto
        return _avancar(uid, data)

    if step == "CATEGORIA":
        if texto not in CATEGORIAS:
            return [_pergunta_categoria()]
        data["categoria_vertical"] = texto
        data.pop("modelo_placa", None)
        if texto == ENDERECAMENTO:
            state.save(uid, "MODELO", data)
            return [_pergunta_modelo()]
        return _avancar(uid, data)

    if step == "MODELO":
        modelo = texto.upper().replace(" ", "")
        if modelo not in MODELOS_PLACA:
            return [_pergunta_modelo()]
        data["modelo_placa"] = modelo
        return _avancar(uid, data)

    if step == "TAMANHO":
        try:
            valor = float(texto.replace(",", "."))
        except ValueError:
            valor = None
        if valor is None or not math.isfinite(valor) or not (0 < valor <= 100000):
            return [Reply("Não entendi. Envie só o número em m², ex: 12,5")]
        data["tamanho_m2"] = round(valor, 2)
        return _avancar(uid, data)

    if step == "MATERIAL":
        material = seguranca.limpar_texto(texto, 80)
        if not material:
            return [Reply("Não entendi. Digite o material utilizado.")]
        data["material"] = material
        return _avancar(uid, data)

    if step == "CONFIRMA":
        if texto == CORRIGIR_PLACA and data.get("tipo_sinal") == TIPO_VERTICAL:
            data.pop("categoria_vertical", None)
            data.pop("modelo_placa", None)
            data.pop("placa_automatica", None)
            data.pop("tamanho_m2", None)
            data.pop("material", None)
            state.save(uid, "CATEGORIA", data)
            return [_pergunta_categoria()]

        if texto == CONFIRMAR:
            data["registrado_em"] = datetime.now(TZ).strftime("%d/%m/%Y %H:%M:%S")
            _aplicar_metadados_nas_fotos(data)
            try:
                armazenamento.adicionar_registro(_registro_final(data))
            except PermissionError:
                return [Reply(
                    "Não consegui gravar no arquivo. Se o CSV estiver aberto no Excel, feche-o "
                    "e toque em Confirmar de novo.", [CONFIRMAR, DESCARTAR])]
            state.reset(uid)
            qtd = len(relatorio.listar_servicos_usuario_hoje(uid))
            return [Reply(
                f"✅ Registro salvo! ({qtd} serviço(s) registrado(s) hoje).\n"
                "Envie a próxima foto ou feche o relatório ao encerrar o turno.",
                [BTN_RELATORIO],
            )]
        if texto == DESCARTAR:
            return cancelar(user_id)
        return _pergunta_confirma(data)

    state.reset(uid)
    return [Reply("Algo saiu do fluxo, vamos recomeçar. Envie a foto do serviço.")]
