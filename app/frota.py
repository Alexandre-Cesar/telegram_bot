"""Lê a lista de veículos disponíveis em frota.csv (editável com o bot rodando)."""
import csv
from pathlib import Path

from . import config
from .seguranca import limpar_texto


def listar_veiculos() -> list[str]:
    caminho = Path(config.FROTA_PATH)
    if not caminho.exists() or caminho.stat().st_size == 0:
        return []

    veiculos: list[str] = []
    with open(caminho, newline="", encoding="utf-8-sig") as f:
        leitor = csv.DictReader(f, delimiter=config.CSV_DELIMITADOR)
        for linha in leitor:
            # Normaliza nomes de colunas caso haja espaço ou ';' extra (ex: 'veiculo; placa;')
            mapa = {(k or "").strip().lower(): (v or "") for k, v in linha.items() if k is not None}
            nome = limpar_texto(mapa.get("veiculo"), 50)
            placa = limpar_texto(mapa.get("placa"), 20).upper()

            if not nome and not placa:
                continue

            item = f"{nome} - {placa}" if (nome and placa) else (nome or placa)
            if item not in veiculos:
                veiculos.append(item)

    return veiculos