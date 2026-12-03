#!/usr/bin/env python3
"""
Genera una portada estática (docs/index.html) con los titulares mas relevantes
de los RSS definidos en feeds.toml.

Solo biblioteca estandar de Python (>= 3.11). No hay nada que instalar.

Uso:  python build.py
"""

from __future__ import annotations

import concurrent.futures
import html
import re
import sys
import tomllib
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

RAIZ = Path(__file__).resolve().parent
# Opcional: python build.py otra-config.toml
CONFIG = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else RAIZ / "feeds.toml"

AGENTE = "Mozilla/5.0 (compatible; PortadaBot/1.0; +https://github.com)"

# Palabras que no distinguen una noticia de otra: se ignoran al agrupar.
PALABRAS_VACIAS = {
    "para", "pero", "como", "sobre", "entre", "desde", "hasta", "este", "esta",
    "estos", "estas", "esto", "sera", "seran", "tras", "mientras", "porque",
    "cuando", "donde", "quien", "cual", "aunque", "todos", "todas", "todo",
    "muy", "mas", "menos", "ante", "bajo", "cada", "ellos", "ellas", "otro",
    "otra", "otros", "otras", "segun", "nuevo", "nueva", "nuevos", "nuevas",
    "ya", "han", "hay", "sus", "con", "una", "unos", "unas", "del", "los",
    "las", "que", "por", "the", "and", "for", "with", "from", "this", "that",
    "will", "says", "said", "after", "over", "into", "about", "what", "have",
    "has", "been", "they", "their", "than", "were", "also", "video", "directo",
    "ultima", "hora", "opinion", "analisis", "claves", "asi", "ser",
}


# ---------------------------------------------------------------------------
# Modelo de datos
# ---------------------------------------------------------------------------

@dataclass
class Noticia:
    titulo: str
    enlace: str
    fuente: str
    seccion: str
    resumen: str = ""
    fecha: datetime | None = None
    puntuacion: float = 0.0
    claves: set[str] = field(default_factory=set)


@dataclass
class Grupo:
    """Una misma historia contada por una o varias fuentes."""
    principal: Noticia
    tambien: list[Noticia] = field(default_factory=list)

    @property
    def fuentes(self) -> list[str]:
        vistas, salida = set(), []
        for n in [self.principal, *self.tambien]:
            if n.fuente not in vistas:
                vistas.add(n.fuente)
                salida.append(n.fuente)
        return salida

    @property
    def puntuacion(self) -> float:
        base = max(n.puntuacion for n in [self.principal, *self.tambien])
        # Que varios medios abran con lo mismo es la mejor senal de importancia.
        return base + 0.35 * (len(self.fuentes) - 1)


# ---------------------------------------------------------------------------
# Descarga y parseo de feeds
# ---------------------------------------------------------------------------

def descargar(url: str, timeout: int) -> bytes:
    peticion = urllib.request.Request(
        url,
        headers={
            "User-Agent": AGENTE,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            "Accept-Encoding": "identity",
        },
    )
    with urllib.request.urlopen(peticion, timeout=timeout) as respuesta:
        return respuesta.read()


def etiqueta(elemento: ET.Element) -> str:
    """Nombre de etiqueta sin el espacio de nombres: '{...}item' -> 'item'."""
    return elemento.tag.rsplit("}", 1)[-1].lower()


def texto_de(nodo: ET.Element, nombres: tuple[str, ...]) -> str:
    for hijo in nodo:
        if etiqueta(hijo) in nombres:
            if hijo.text and hijo.text.strip():
                return hijo.text
    return ""


def enlace_de(nodo: ET.Element) -> str:
    # Atom: <link rel="alternate" href="...">  |  RSS: <link>https://...</link>
    reserva = ""
    for hijo in nodo:
        if etiqueta(hijo) != "link":
            continue
        href = hijo.attrib.get("href", "").strip()
        rel = hijo.attrib.get("rel", "alternate")
        if href and rel == "alternate":
            return href
        if href and not reserva:
            reserva = href
        if hijo.text and hijo.text.strip():
            return hijo.text.strip()
    if not reserva:
        reserva = texto_de(nodo, ("guid", "id")).strip()
        if not reserva.startswith("http"):
            reserva = ""
    return reserva


def parsear_fecha(bruto: str) -> datetime | None:
    bruto = (bruto or "").strip()
    if not bruto:
        return None
    try:  # RFC 822: "Thu, 03 Dec 2026 21:49:00 +0100"
        fecha = parsedate_to_datetime(bruto)
        return fecha if fecha.tzinfo else fecha.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:  # ISO 8601: "2026-12-03T21:49:00Z"
        fecha = datetime.fromisoformat(bruto.replace("Z", "+00:00"))
        return fecha if fecha.tzinfo else fecha.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def limpiar(bruto: str, maximo: int = 200) -> str:
    """Quita etiquetas HTML y recorta por palabra."""
    texto = re.sub(r"<[^>]+>", " ", bruto or "")
    texto = html.unescape(texto)
    texto = re.sub(r"\s+", " ", texto).strip()
    if len(texto) <= maximo:
        return texto
    recorte = texto[:maximo].rsplit(" ", 1)[0]
    return recorte + "…"


def raiz_palabra(palabra: str) -> str:
    """Lematizacion minima: iguala singular y plural ('tipos'/'tipo')."""
    for final in ("es", "s"):
        if len(palabra) > 4 + len(final) - 1 and palabra.endswith(final):
            return palabra[: -len(final)]
    return palabra


def claves_de(titulo: str) -> set[str]:
    """Palabras significativas del titular, sin tildes, para comparar historias."""
    plano = unicodedata.normalize("NFKD", titulo.lower())
    plano = "".join(c for c in plano if not unicodedata.combining(c))
    plano = re.sub(r"[^a-z0-9ñ ]+", " ", plano)
    return {
        raiz_palabra(p)
        for p in plano.split()
        if len(p) > 3 and p not in PALABRAS_VACIAS
    }


def leer_feed(fuente: dict, seccion: str, ajustes: dict) -> tuple[list[Noticia], str | None]:
    """Devuelve (noticias, error). error es None si todo ha ido bien."""
    nombre, url = fuente["nombre"], fuente["url"]
    try:
        crudo = descargar(url, ajustes["timeout"])
    except urllib.error.HTTPError as e:
        return [], f"HTTP {e.code}"
    except Exception as e:
        return [], type(e).__name__

    try:
        raiz = ET.fromstring(crudo)
    except ET.ParseError:
        return [], "XML invalido"

    elementos = [e for e in raiz.iter() if etiqueta(e) in ("item", "entry")]
    if not elementos:
        return [], "sin items"

    ahora = datetime.now(timezone.utc)
    limite = ahora - timedelta(hours=ajustes["horas_maximas"])
    semivida = max(ajustes["semivida_horas"], 0.5)
    total = len(elementos)
    noticias: list[Noticia] = []

    for indice, elemento in enumerate(elementos[: ajustes["items_por_feed"]]):
        titulo = limpiar(texto_de(elemento, ("title",)), 300)
        enlace = enlace_de(elemento)
        if not titulo or not enlace:
            continue

        fecha = parsear_fecha(
            texto_de(elemento, ("pubdate", "published", "updated", "date", "modified"))
        )
        if fecha and fecha < limite:
            continue
        if fecha and fecha > ahora + timedelta(hours=6):
            fecha = ahora  # feeds con la hora mal puesta

        # El orden del feed refleja la jerarquia editorial del medio.
        peso_posicion = 1.0 - (indice / max(total, 1)) * 0.6
        if fecha:
            horas = max((ahora - fecha).total_seconds() / 3600, 0)
            frescura = 0.5 ** (horas / semivida)
        else:
            frescura = 0.5
        puntuacion = peso_posicion * (0.4 + 0.6 * frescura)

        noticias.append(
            Noticia(
                titulo=titulo,
                enlace=enlace.strip(),
                fuente=nombre,
                seccion=seccion,
                resumen=limpiar(
                    texto_de(elemento, ("description", "summary", "subtitle")),
                    ajustes["largo_resumen"],
                ),
                fecha=fecha,
                puntuacion=puntuacion,
                claves=claves_de(titulo),
            )
        )
    return noticias, None


# ---------------------------------------------------------------------------
# Agrupacion de historias repetidas
# ---------------------------------------------------------------------------

def misma_historia(a: set[str], b: set[str], umbral: float) -> bool:
    """
    Dos titulares cuentan lo mismo si comparten buena parte de sus palabras
    significativas. Se usa el coeficiente de solapamiento (|a n b| / min) en vez
    de Jaccard: los medios parafrasean, y Jaccard castiga al titular mas largo.
    """
    comunes = len(a & b)
    if comunes < 2 or len(a) < 2 or len(b) < 2:
        return False
    menor = min(len(a), len(b))
    if menor >= 3:
        return comunes / menor >= umbral
    # Titulares muy cortos: exigir casi identidad para no agrupar de mas.
    return comunes / len(a | b) >= 0.6


def agrupar(noticias: list[Noticia], umbral: float) -> list[Grupo]:
    grupos: list[Grupo] = []
    enlaces_vistos: set[str] = set()

    for noticia in sorted(noticias, key=lambda n: n.puntuacion, reverse=True):
        enlace_normal = noticia.enlace.split("?")[0].rstrip("/")
        if enlace_normal in enlaces_vistos:
            continue
        enlaces_vistos.add(enlace_normal)

        for grupo in grupos:
            if misma_historia(noticia.claves, grupo.principal.claves, umbral):
                grupo.tambien.append(noticia)
                break
        else:
            grupos.append(Grupo(principal=noticia))

    return sorted(grupos, key=lambda g: g.puntuacion, reverse=True)


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------

def hace(fecha: datetime | None, ahora: datetime) -> str:
    if not fecha:
        return ""
    minutos = int((ahora - fecha).total_seconds() // 60)
    if minutos < 2:
        return "ahora mismo"
    if minutos < 60:
        return f"hace {minutos} min"
    horas = minutos // 60
    if horas < 24:
        return f"hace {horas} h"
    dias = horas // 24
    return "ayer" if dias == 1 else f"hace {dias} dias"


def esc(texto: str) -> str:
    return html.escape(texto, quote=True)


def tarjeta(grupo: Grupo, ahora: datetime, destacada: bool = False) -> str:
    n = grupo.principal
    fuentes = grupo.fuentes
    meta = [esc(fuentes[0])]
    momento = hace(n.fecha, ahora)
    if momento:
        meta.append(momento)
    resumen = (
        f'<p class="resumen">{esc(n.resumen)}</p>'
        if n.resumen and (destacada or len(n.resumen) > 40)
        else ""
    )
    otras = (
        f'<p class="tambien">Tambien en {esc(", ".join(fuentes[1:]))}</p>'
        if len(fuentes) > 1
        else ""
    )
    clase = "noticia destacada" if destacada else "noticia"
    return f"""      <article class="{clase}">
        <p class="meta">{' &middot; '.join(meta)}</p>
        <h3><a href="{esc(n.enlace)}" target="_blank" rel="noopener noreferrer">{esc(n.titulo)}</a></h3>
        {resumen}
        {otras}
      </article>"""


PLANTILLA = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{titulo}</title>
<style>
:root {{
  --fondo: #fbfaf8; --papel: #ffffff; --texto: #1a1a19; --suave: #6b6b66;
  --linea: #e3e0d9; --acento: #8c2f1f; --destacado: #f4f1ea;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --fondo: #14141a; --papel: #1c1c23; --texto: #eceae6; --suave: #9b9a95;
    --linea: #2e2e38; --acento: #e08a74; --destacado: #22222b;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; background: var(--fondo); color: var(--texto);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
  line-height: 1.5; -webkit-font-smoothing: antialiased;
}}
.contenedor {{ max-width: 1100px; margin: 0 auto; padding: 0 20px 64px; }}
header.principal {{
  border-bottom: 2px solid var(--texto); margin-bottom: 28px;
  padding: 36px 0 14px; display: flex; flex-wrap: wrap;
  align-items: baseline; justify-content: space-between; gap: 8px;
}}
header.principal h1 {{
  font-family: Georgia, "Times New Roman", serif; font-size: 2.1rem;
  margin: 0; letter-spacing: -0.02em;
}}
header.principal .sello {{ color: var(--suave); font-size: 0.82rem; }}
h2.seccion {{
  font-family: Georgia, serif; font-size: 1.1rem; text-transform: uppercase;
  letter-spacing: 0.08em; margin: 40px 0 14px; padding-bottom: 6px;
  border-bottom: 1px solid var(--linea);
}}
.rejilla {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 18px; }}
.noticia {{
  background: var(--papel); border: 1px solid var(--linea); border-radius: 10px;
  padding: 16px 18px;
}}
.noticia h3 {{
  font-family: Georgia, serif; font-size: 1.05rem; font-weight: 600;
  margin: 4px 0 0; line-height: 1.32;
}}
.noticia a {{ color: inherit; text-decoration: none; }}
.noticia a:hover {{ text-decoration: underline; text-decoration-color: var(--acento); }}
.meta {{
  margin: 0; font-size: 0.72rem; text-transform: uppercase;
  letter-spacing: 0.06em; color: var(--acento); font-weight: 600;
}}
.resumen {{ margin: 8px 0 0; font-size: 0.88rem; color: var(--suave); }}
.tambien {{ margin: 8px 0 0; font-size: 0.76rem; color: var(--suave); font-style: italic; }}
.rejilla.portada {{ grid-template-columns: repeat(auto-fill, minmax(330px, 1fr)); }}
.destacada {{ background: var(--destacado); border-color: transparent; }}
.destacada h3 {{ font-size: 1.3rem; }}
.destacada:first-child {{ grid-column: 1 / -1; }}
.destacada:first-child h3 {{ font-size: 1.7rem; }}
footer {{
  margin-top: 56px; padding-top: 18px; border-top: 1px solid var(--linea);
  font-size: 0.78rem; color: var(--suave);
}}
footer h4 {{ margin: 0 0 8px; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em; }}
footer ul {{ margin: 0; padding-left: 18px; }}
.fallo {{ color: var(--acento); font-weight: 600; }}
</style>
</head>
<body>
<div class="contenedor">
<header class="principal">
  <h1>{titulo}</h1>
  <span class="sello">Actualizado {sello}</span>
</header>
{cuerpo}
<footer>
  <h4>Estado de las fuentes</h4>
  <ul>
{estado}
  </ul>
  <p>{resumen_estado} &middot; Pagina generada por <code>build.py</code>. Los titulares y resumenes
  pertenecen a cada medio; pulsa el titular para leer la noticia en su web.</p>
</footer>
</div>
</body>
</html>
"""


def render(secciones: list[tuple[str, list[Grupo]]], portada: list[Grupo],
           estado: list[tuple[str, str | None]], ajustes: dict, ahora_local: datetime) -> str:
    partes: list[str] = []

    if portada:
        partes.append('<h2 class="seccion">Lo mas importante</h2>')
        partes.append('<div class="rejilla portada">')
        partes += [tarjeta(g, ahora_local, destacada=True) for g in portada]
        partes.append("</div>")

    for nombre, grupos in secciones:
        if not grupos:
            continue
        partes.append(f'<h2 class="seccion">{esc(nombre)}</h2>')
        partes.append('<div class="rejilla">')
        partes += [tarjeta(g, ahora_local) for g in grupos]
        partes.append("</div>")

    if not portada and not any(g for _, g in secciones):
        partes.append(
            "<p>No se ha podido recuperar ninguna noticia. Revisa el estado de las "
            "fuentes mas abajo.</p>"
        )

    lineas_estado = []
    for nombre, error in estado:
        if error:
            lineas_estado.append(
                f'    <li class="fallo">{esc(nombre)}: {esc(error)} &rarr; '
                f"revisa su URL en feeds.toml</li>"
            )
        else:
            lineas_estado.append(f"    <li>{esc(nombre)}: correcto</li>")

    fallos = sum(1 for _, e in estado if e)
    resumen_estado = (
        f"{len(estado) - fallos} de {len(estado)} fuentes correctas"
        if fallos
        else f"Las {len(estado)} fuentes responden correctamente"
    )

    return PLANTILLA.format(
        titulo=esc(ajustes["titulo"]),
        sello=ahora_local.strftime("%d/%m/%Y a las %H:%M"),
        cuerpo="\n".join(partes),
        estado="\n".join(lineas_estado),
        resumen_estado=resumen_estado,
    )


# ---------------------------------------------------------------------------
# Programa principal
# ---------------------------------------------------------------------------

def cargar_config() -> tuple[dict, list[dict]]:
    with CONFIG.open("rb") as f:
        datos = tomllib.load(f)

    ajustes = {
        "titulo": "Mi portada",
        "zona_horaria": "Europe/Madrid",
        "horas_maximas": 24,
        "semivida_horas": 10,
        "items_por_feed": 25,
        "titulares_por_seccion": 12,
        "destacados_portada": 5,
        "largo_resumen": 200,
        "umbral_agrupacion": 0.5,
        "timeout": 25,
        "salida": "docs/index.html",
    }
    ajustes.update(datos.get("ajustes", {}))
    secciones = datos.get("seccion", [])
    if not secciones:
        sys.exit("feeds.toml no define ninguna [[seccion]].")
    return ajustes, secciones


def main() -> int:
    ajustes, secciones_cfg = cargar_config()
    zona = ZoneInfo(ajustes["zona_horaria"])
    ahora_utc = datetime.now(timezone.utc)

    trabajos = [
        (fuente, seccion["nombre"])
        for seccion in secciones_cfg
        for fuente in seccion.get("fuentes", [])
    ]

    resultados: dict[str, list[Noticia]] = {s["nombre"]: [] for s in secciones_cfg}
    estado: list[tuple[str, str | None]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futuros = {
            pool.submit(leer_feed, fuente, seccion, ajustes): (fuente, seccion)
            for fuente, seccion in trabajos
        }
        for futuro in concurrent.futures.as_completed(futuros):
            fuente, seccion = futuros[futuro]
            noticias, error = futuro.result()
            estado.append((fuente["nombre"], error))
            resultados[seccion].extend(noticias)
            marca = f"ERROR ({error})" if error else f"{len(noticias)} titulares"
            print(f"  {fuente['nombre']:<28} {marca}")

    estado.sort(key=lambda par: (par[1] is None, par[0].lower()))

    # Agrupar por seccion y elegir los destacados de portada.
    agrupadas = [
        (s["nombre"], agrupar(resultados[s["nombre"]], ajustes["umbral_agrupacion"]))
        for s in secciones_cfg
    ]

    candidatos = sorted(
        (g for _, grupos in agrupadas for g in grupos if len(g.fuentes) > 1),
        key=lambda g: g.puntuacion,
        reverse=True,
    )
    portada = candidatos[: ajustes["destacados_portada"]]
    promovidos = {id(g) for g in portada}

    secciones_final = [
        (nombre, [g for g in grupos if id(g) not in promovidos][: ajustes["titulares_por_seccion"]])
        for nombre, grupos in agrupadas
    ]

    salida = Path(ajustes["salida"])
    if not salida.is_absolute():
        salida = RAIZ / salida
    salida.parent.mkdir(parents=True, exist_ok=True)
    salida.write_text(
        render(secciones_final, portada, estado, ajustes, ahora_utc.astimezone(zona)),
        encoding="utf-8",
    )

    total = sum(len(g) for _, g in secciones_final) + len(portada)
    fallos = sum(1 for _, e in estado if e)
    print(f"\n{ajustes['salida']}: {total} historias, {fallos} fuentes con error")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
