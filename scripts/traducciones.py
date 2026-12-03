"""
Gestor de traducciones sin depender de gettext/xgettext (que no está en Windows).

  python scripts/traducciones.py extraer   -> escanea plantillas y .py, y crea/
                                              actualiza locale/en/LC_MESSAGES/django.po
                                              conservando las traducciones ya hechas.
  python scripts/traducciones.py compilar  -> django.po -> django.mo (con polib)

El español es el idioma fuente (msgid = texto en español), así que solo se
genera catálogo para inglés.
"""
import re
import sys
from pathlib import Path

import polib

RAIZ = Path(__file__).resolve().parent.parent
PO = RAIZ / "locale" / "en" / "LC_MESSAGES" / "django.po"

RE_TRANS = re.compile(r"{%\s*trans(?:late)?\s+(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')")
RE_BLOCK = re.compile(
    r"{%\s*blocktranslate[^%]*%}(.*?){%\s*endblocktranslate\s*%}",
    re.DOTALL,
)
RE_PY = re.compile(r"\b_\(\s*(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')\s*\)")


def _limpiar_literal(txt):
    txt = txt[1:-1]
    return txt.replace('\\"', '"').replace("\\'", "'")


def _norm(t):
    t = re.sub(r"\s+", " ", t).strip()
    # Django convierte {{ var }} -> %(var)s al generar el msgid de blocktranslate.
    t = re.sub(r"\{\{\s*(\w+)\s*\}\}", r"%(\1)s", t)
    return t


def extraer():
    singulares = []
    plurales = []          # (msgid, msgid_plural)
    vistos = set()

    def agregar(s):
        s = _norm(s) if False else s.strip()
        if s and s not in vistos:
            vistos.add(s)
            singulares.append(s)

    for ext, patrones in ((".html", ("html",)), (".py", (RE_PY,))):
        for archivo in RAIZ.rglob(f"*{ext}"):
            if "venv" in archivo.parts or "scripts" in archivo.parts:
                continue
            texto = archivo.read_text(encoding="utf-8", errors="ignore")
            if ext == ".html":
                for m in RE_TRANS.finditer(texto):
                    agregar(_limpiar_literal(m.group(1)))
                for m in RE_BLOCK.finditer(texto):
                    cuerpo = m.group(1)
                    if "{% plural %}" in cuerpo:
                        sg, pl = cuerpo.split("{% plural %}", 1)
                        par = (_norm(sg), _norm(pl))
                        if par not in vistos:
                            vistos.add(par)
                            plurales.append(par)
                    else:
                        agregar(_norm(cuerpo))
            else:
                for m in RE_PY.finditer(texto):
                    agregar(_limpiar_literal(m.group(1)))

    previas = {}
    previas_pl = {}
    if PO.exists():
        for e in polib.pofile(str(PO)):
            if e.msgid_plural and (e.msgstr_plural.get("0") or e.msgstr_plural.get(0)):
                previas_pl[e.msgid] = dict(e.msgstr_plural)
            elif e.msgstr:
                previas[e.msgid] = e.msgstr

    po = polib.POFile()
    po.metadata = {
        "Project-Id-Version": "ZeraGest",
        "Language": "en",
        "MIME-Version": "1.0",
        "Content-Type": "text/plain; charset=UTF-8",
        "Content-Transfer-Encoding": "8bit",
        "Plural-Forms": "nplurals=2; plural=(n != 1);",
    }
    for mid in sorted(singulares, key=str.lower):
        po.append(polib.POEntry(msgid=mid, msgstr=previas.get(mid, "")))
    for sg, pl in sorted(plurales):
        prev = previas_pl.get(sg, {})
        po.append(polib.POEntry(
            msgid=sg, msgid_plural=pl,
            msgstr_plural={0: prev.get(0, prev.get("0", "")),
                           1: prev.get(1, prev.get("1", ""))},
        ))

    PO.parent.mkdir(parents=True, exist_ok=True)
    po.save(str(PO))
    faltan = sum(1 for e in po if not (e.msgstr or any(e.msgstr_plural.values())))
    print(f"{len(po)} cadenas · {faltan} sin traducir · {PO}")


def compilar():
    if not PO.exists():
        sys.exit("No existe django.po; corre 'extraer' primero.")
    po = polib.pofile(str(PO))
    po.save_as_mofile(str(PO.with_suffix(".mo")))
    faltan = [
        e.msgid for e in po
        if e.msgid and not (e.msgstr or any(e.msgstr_plural.values()))
    ]
    print(f"compilado: {PO.with_suffix('.mo')}  ({len(po) - len(faltan)}/{len(po)} traducidas)")
    if faltan:
        print("Sin traducir:")
        for m in faltan[:40]:
            print("  -", m)


if __name__ == "__main__":
    accion = sys.argv[1] if len(sys.argv) > 1 else "extraer"
    {"extraer": extraer, "compilar": compilar}.get(accion, extraer)()
