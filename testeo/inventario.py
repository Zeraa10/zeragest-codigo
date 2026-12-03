"""Muestra cuántas filas tiene cada tabla (solo lectura).
Uso: python testeo/inventario.py"""
import _entorno

for tabla, n in _entorno.inventario().items():
    print(f"{tabla:40s} {n}")
