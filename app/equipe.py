"""Lê a lista de encarregados e ajudantes de equipe.csv (editável com o bot rodando)."""
import csv
from pathlib import Path

from . import config
from .seguranca import limpar_texto


def _carregar() -> tuple[list[str], list[str]]:
    caminho = Path(config.EQUIPE_PATH)
    if not caminho.exists() or caminho.stat().st_size == 0:
        return [], []

    encarregados: list[str] = []
    ajudantes: list[str] = []

    with open(caminho, newline="", encoding="utf-8-sig") as f:
        leitor = csv.DictReader(f, delimiter=config.CSV_DELIMITADOR)
        for linha in leitor:
            funcao = (linha.get("funcao") or "").strip().lower()
            nome = limpar_texto(linha.get("nome"), 60)
            if not nome:
                continue
            if funcao == "encarregado" and nome not in encarregados:
                encarregados.append(nome)
            elif funcao == "ajudante" and nome not in ajudantes:
                ajudantes.append(nome)

    return encarregados, ajudantes


def listar_encarregados() -> list[str]:
    return _carregar()[0]


def listar_ajudantes() -> list[str]:
    return _carregar()[1]