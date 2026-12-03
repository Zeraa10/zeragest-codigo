"""Utilidades de texto compartidas por el bot (evita imports circulares)."""

_ACENTOS = str.maketrans("áéíóúüàèìòùâêîôûäëïöñ", "aeiouuaeiouaeiouaeion")


def normalizar(texto: str) -> str:
    """Minúsculas, sin tildes ni diéresis, sin espacios sobrantes."""
    return (texto or "").lower().translate(_ACENTOS).strip()


def palabras(texto: str) -> set[str]:
    """Conjunto de palabras del texto ya normalizado, sin signos."""
    limpio = normalizar(texto)
    for signo in "¿?¡!.,;:()\"'":
        limpio = limpio.replace(signo, " ")
    return {p for p in limpio.split() if p}
