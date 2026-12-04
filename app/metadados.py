"""Injeta metadados EXIF (GPS e Data/Hora extraídos via OCR) diretamente nos arquivos JPEG."""
import io
from datetime import datetime
from pathlib import Path

import httpx
import piexif
from PIL import Image, ImageOps


def geocodificar_endereco(rua: str | None, bairro: str | None, cidade: str | None) -> tuple[float | None, float | None]:
    """Fallback gratuito: se o carimbo da foto só tinha endereço (sem nº de GPS), busca lat/lon no OpenStreetMap."""
    partes = [p.strip() for p in (rua, bairro, cidade or "Brasília", "DF", "Brasil") if p and p.strip()]
    if len(partes) <= 3:  # Sem rua nem bairro
        return None, None

    consulta = ", ".join(partes)
    try:
        resp = httpx.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": consulta, "format": "json", "limit": 1},
            headers={"User-Agent": "BotSinalizacaoViariaDF/1.0"},
            timeout=8,
        )
        if resp.status_code == 200 and resp.json():
            item = resp.json()[0]
            return round(float(item["lat"]), 6), round(float(item["lon"]), 6)
    except Exception as e:  # noqa: BLE001
        print("[GEO] Aviso: não foi possível geocodificar endereço:", repr(e))
    return None, None


def _decimal_para_dms(valor: float) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    """Converte coordenada decimal (ex: -15.853785) para Graus/Minutos/Segundos racionais do EXIF."""
    v = abs(float(valor))
    graus = int(v)
    minutos_float = (v - graus) * 60
    minutos = int(minutos_float)
    segundos = round((minutos_float - minutos) * 60 * 10000)
    return ((graus, 1), (minutos, 1), (segundos, 10000))


def _converter_data_exif(data_hora_ia: str | None, registrado_em: str | None) -> bytes:
    """Converte a data lida pela IA ou a data do registro para o formato EXIF 'YYYY:MM:DD HH:MM:SS'."""
    for texto in (data_hora_ia, registrado_em):
        if not texto or not str(texto).strip():
            continue
        limpo = str(texto).strip()
        for fmt in (
            "%d/%m/%Y %H:%M:%S",
            "%d/%m/%Y %H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%Y:%m:%d %H:%M:%S",
            "%d-%m-%Y %H:%M:%S",
        ):
            try:
                dt = datetime.strptime(limpo, fmt)
                return dt.strftime("%Y:%m:%d %H:%M:%S").encode("ascii")
            except ValueError:
                continue
    return datetime.now().strftime("%Y:%m:%d %H:%M:%S").encode("ascii")


def _garantir_jpeg(conteudo: bytes) -> bytes:
    """Garante que o arquivo seja um JPEG padrão (caso tenha vindo PNG ou WEBP)."""
    if conteudo[:2] == b"\xff\xd8":
        return conteudo
    with Image.open(io.BytesIO(conteudo)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        return buf.getvalue()


def gravar_exif_arquivo(
    caminho: Path,
    latitude: float | None,
    longitude: float | None,
    data_hora_ia: str | None = None,
    registrado_em: str | None = None,
) -> Path:
    """Injeta GPS e Data/Hora no arquivo físico em dados/fotos/ (convertendo para .jpg se necessário)."""
    if not caminho or not caminho.is_file():
        return caminho

    bruto = _garantir_jpeg(caminho.read_bytes())

    try:
        exif_dict = piexif.load(bruto)
    except Exception:  # noqa: BLE001
        exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "thumbnail": None}

    # 1. Injeta coordenadas GPS (exigidas pelo sistema importador)
    if latitude is not None and longitude is not None:
        lat = float(latitude)
        lon = float(longitude)
        exif_dict["GPS"] = {
            piexif.GPSIFD.GPSVersionID: (2, 3, 0, 0),
            piexif.GPSIFD.GPSLatitudeRef: b"S" if lat < 0 else b"N",
            piexif.GPSIFD.GPSLatitude: _decimal_para_dms(lat),
            piexif.GPSIFD.GPSLongitudeRef: b"W" if lon < 0 else b"E",
            piexif.GPSIFD.GPSLongitude: _decimal_para_dms(lon),
        }

    # 2. Injeta Data e Hora originais (preenche a coluna 'Data' do sistema importador)
    dt_bytes = _converter_data_exif(data_hora_ia, registrado_em)
    exif_dict.setdefault("0th", {})[piexif.ImageIFD.DateTime] = dt_bytes
    exif_dict.setdefault("Exif", {})[piexif.ExifIFD.DateTimeOriginal] = dt_bytes
    exif_dict["Exif"][piexif.ExifIFD.DateTimeDigitized] = dt_bytes

    exif_bytes = piexif.dump(exif_dict)
    saida = io.BytesIO()
    piexif.insert(exif_bytes, bruto, saida)

    # Se a imagem original era .png/.webp, salva como .jpg para suportar EXIF padrão
    destino = caminho.with_suffix(".jpg") if caminho.suffix.lower() not in (".jpg", ".jpeg") else caminho
    destino.write_bytes(saida.getvalue())
    if destino != caminho and caminho.exists():
        caminho.unlink(missing_ok=True)

    return destino