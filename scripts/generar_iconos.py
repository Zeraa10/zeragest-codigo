"""Genera los íconos para «Agregar a pantalla de inicio» (iPhone, Android, tablets).

  python scripts/generar_iconos.py

Toma el isotipo ZG a color (static/img/isotipo.png) y lo centra sobre fondo
blanco cuadrado (iOS rellena la transparencia de negro, por eso el fondo es
sólido). Salida en static/img/iconos/:

- apple-touch-icon.png (180)   iPhone / iPad
- icono-192.png, icono-512.png Android / manifest
- icono-maskable-512.png       Android con máscara (el logo dentro de la
                                «zona segura» del 80 %, para que no se corte)
- favicon-32.png               pestaña del navegador
"""
from pathlib import Path

from PIL import Image

RAIZ = Path(__file__).resolve().parent.parent
ORIGEN = RAIZ / "static" / "img" / "isotipo.png"
DESTINO = RAIZ / "static" / "img" / "iconos"
FONDO = (255, 255, 255, 255)

# (archivo, lado en px, ancho del logo como fracción del lado)
ICONOS = [
    ("apple-touch-icon.png", 180, 0.72),
    ("icono-192.png", 192, 0.72),
    ("icono-512.png", 512, 0.72),
    ("icono-maskable-512.png", 512, 0.60),
    ("favicon-32.png", 32, 0.92),
]


def generar(lado: int, fraccion: float, logo: Image.Image) -> Image.Image:
    lienzo = Image.new("RGBA", (lado, lado), FONDO)
    ancho = round(lado * fraccion)
    alto = round(logo.height * ancho / logo.width)
    reducido = logo.resize((ancho, alto), Image.LANCZOS)
    lienzo.alpha_composite(reducido, ((lado - ancho) // 2, (lado - alto) // 2))
    return lienzo.convert("RGB")


def main():
    logo = Image.open(ORIGEN).convert("RGBA")
    logo = logo.crop(logo.getbbox())  # sin márgenes transparentes
    DESTINO.mkdir(parents=True, exist_ok=True)
    for nombre, lado, fraccion in ICONOS:
        generar(lado, fraccion, logo).save(DESTINO / nombre, optimize=True)
        print("ok", nombre, lado)


if __name__ == "__main__":
    main()
