"""Almacenamiento de archivos estáticos con huella en el nombre.

`collectstatic` guarda cada archivo con un hash de su contenido
(`js/main.f98d53e43c76.js`) y `{% static %}` apunta a esa versión. Así, después
de cada despliegue el navegador descarga lo nuevo en vez de quedarse con el CSS
o el JS viejos de su caché.

Si un archivo no está en el manifiesto ni en STATIC_ROOT (en pruebas, o en
desarrollo sin `collectstatic`), se usa su nombre normal en vez de lanzar un
error 500: en el peor caso se pierde la huella, nunca la página.
"""
from django.contrib.staticfiles.storage import ManifestStaticFilesStorage


class EstaticosConHuella(ManifestStaticFilesStorage):
    manifest_strict = False

    def stored_name(self, name):
        try:
            return super().stored_name(name)
        except ValueError:
            return name
