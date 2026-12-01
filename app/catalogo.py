"""Catálogo de placas padrão: tamanho e material pré-definidos por tipo / categoria / modelo.

O arquivo (catalogo_placas.csv por padrão) pode ser editado no Excel ou no Bloco de Notas com
o bot rodando: a mudança vale na próxima mensagem, sem reiniciar. Para conferir o arquivo:

    python -m app.catalogo
"""
import csv
import math
from pathlib import Path

from . import config
from .seguranca import limpar_texto

COLUNAS = ["tipo_sinal", "categoria", "modelo", "largura_m", "altura_m", "area_m2", "material"]
_cache: dict = {"mtime": None, "itens": {}}


def _txt(valor) -> str:
    return valor.strip() if isinstance(valor, str) else ""


def _numero(texto) -> float | None:
    """Aceita vírgula ou ponto decimal; vazio, texto ou valor <= 0 viram None."""
    try:
        n = float(_txt(texto).replace(",", "."))
    except ValueError:
        return None
    return n if math.isfinite(n) and n > 0 else None


def _chave(tipo, categoria, modelo) -> tuple[str, str, str]:
    return (_txt(tipo).casefold(), _txt(categoria).casefold(), _txt(modelo).upper())


def _ler(caminho: Path) -> tuple[dict, list[str]]:
    itens, avisos = {}, []
    with open(caminho, newline="", encoding="utf-8-sig") as f:
        leitor = csv.DictReader(f, delimiter=config.CATALOGO_DELIMITADOR)
        faltando = [c for c in COLUNAS if c not in (leitor.fieldnames or [])]
        if faltando:
            raise ValueError("faltam colunas no catálogo: " + ", ".join(faltando))
        for n, linha in enumerate(leitor, start=2):  # linha 1 é o cabeçalho
            if not any(_txt(v) for v in linha.values()):
                continue  # linha em branco
            chave = _chave(linha["tipo_sinal"], linha["categoria"], linha["modelo"])
            area = _numero(linha["area_m2"])
            if area is None:
                largura, altura = _numero(linha["largura_m"]), _numero(linha["altura_m"])
                if largura and altura:
                    area = round(largura * altura, 4)
            if chave in itens:
                avisos.append(f"linha {n}: repete uma combinação anterior, vale a última")
            itens[chave] = {"tamanho_m2": area, "material": limpar_texto(linha["material"], 80), "linha": n}
    return itens, avisos


def _carregar() -> dict:
    """Lê o arquivo só quando ele muda. Se estiver inválido, mantém a versão anterior."""
    caminho = Path(config.CATALOGO_PATH)
    try:
        mtime = caminho.stat().st_mtime
    except OSError:
        return {}
    if _cache["mtime"] == mtime:
        return _cache["itens"]
    try:
        itens, _ = _ler(caminho)
    except Exception as e:  # noqa: BLE001 - arquivo aberto/mal editado: não derruba o bot
        print("catálogo inválido, mantendo a versão anterior:", repr(e))
        _cache["mtime"] = mtime  # não repete o aviso a cada mensagem; salvar de novo recarrega
        return _cache["itens"]
    _cache.update(mtime=mtime, itens=itens)
    return itens


def buscar(tipo, categoria=None, modelo=None) -> dict:
    """Devolve {'tamanho_m2': float|None, 'material': str|None} para o tipo/categoria/modelo."""
    item = _carregar().get(_chave(tipo, categoria, modelo))
    if not item:
        return {"tamanho_m2": None, "material": None}
    return {"tamanho_m2": item["tamanho_m2"], "material": item["material"]}


def main():
    """Confere o arquivo e mostra, para cada placa, o que está preenchido."""
    from . import flow  # import aqui para evitar ciclo (flow usa este módulo)

    caminho = Path(config.CATALOGO_PATH)
    if not caminho.exists():
        print(f"Arquivo não encontrado: {caminho.resolve()}")
        return
    itens, avisos = _ler(caminho)
    esperados = [(flow.TIPO_VERTICAL, flow.ENDERECAMENTO, m) for m in flow.MODELOS_PLACA]
    esperados.append((flow.TIPO_VERTICAL, flow.CATEGORIAS[1], ""))
    completos = 0
    for tipo, categoria, modelo in esperados:
        item = itens.get(_chave(tipo, categoria, modelo))
        nome = f"{categoria} {modelo}".strip()
        if not item:
            print(f"  {'sem linha':<26}{nome}")
            continue
        falta = [campo for campo, v in (("tamanho", item["tamanho_m2"]), ("material", item["material"])) if not v]
        if falta:
            print(f"  {'falta ' + ' e '.join(falta):<26}{nome}")
        else:
            completos += 1
            print(f"  {'ok':<26}{nome}: {item['tamanho_m2']} m², {item['material']}")
    conhecidas = {_chave(*e) for e in esperados}
    for chave, item in itens.items():
        if chave not in conhecidas:
            avisos.append(f"linha {item['linha']}: {chave} não corresponde a nenhuma placa conhecida")
    print(f"\n{completos} de {len(esperados)} placas completas (as demais perguntam o que falta).")
    for aviso in avisos:
        print("AVISO:", aviso)


if __name__ == "__main__":
    main()
