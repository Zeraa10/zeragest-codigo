from django.db import models
from django.utils.translation import gettext_lazy as _

from .festivos import es_festivo


class EventoWhatsApp(models.Model):
    """Registro crudo de cada evento entrante que manda WAHA por webhook.

    Es una tabla de **soporte** (gestionada por Django), NO una tabla de
    negocio. Cumple dos funciones:

    1. Auditoría: guarda el payload tal como lo envía WAHA, para depurar.
    2. Idempotencia: WAHA puede reintentar el webhook si no responde 200 a
       tiempo. El id de mensaje único (campo `wamid`, heredado del nombre de
       la integración anterior) evita procesar dos veces el mismo mensaje.
    """

    class TipoMensaje(models.TextChoices):
        TEXT = "text", _("Texto")
        IMAGE = "image", _("Imagen")
        AUDIO = "audio", _("Audio")
        VIDEO = "video", _("Video")
        DOCUMENT = "document", _("Documento")
        STICKER = "sticker", _("Sticker")
        LOCATION = "location", _("Ubicación")
        CONTACTS = "contacts", _("Contactos")
        BUTTON = "button", _("Botón")
        INTERACTIVE = "interactive", _("Interactivo")
        ORDER = "order", _("Pedido")
        SYSTEM = "system", _("Sistema")
        UNKNOWN = "unknown", _("Desconocido")
        OTRO = "otro", _("Otro")

    # Nombre de campo heredado de la integración anterior (Cloud API de Meta);
    # se mantiene tal cual para no requerir una migración — hoy guarda el id
    # de mensaje que asigna WAHA.
    wamid = models.CharField(
        _("ID de mensaje de Meta"),
        max_length=200,
        unique=True,
    )

    numero = models.CharField(
        _("número"),
        max_length=30,
        blank=True,
    )

    tipo_mensaje = models.CharField(
        _("tipo de mensaje"),
        max_length=20,
        choices=TipoMensaje.choices,
        default=TipoMensaje.OTRO,
    )

    texto = models.TextField(
        _("texto"),
        blank=True,
    )

    payload = models.JSONField(
        _("payload crudo"),
        default=dict,
    )

    timestamp_meta = models.DateTimeField(
        _("marca de tiempo de Meta"),
        null=True,
        blank=True,
    )

    procesado = models.BooleanField(
        _("procesado"),
        default=False,
    )

    error = models.TextField(
        _("error"),
        blank=True,
    )

    # Referencia "blanda" al `MensajeWhatsApp` que se creó en la bandeja.
    # `mensaje_whatsapp` es una tabla de negocio gestionada por fuera
    # (managed=False); guardar solo el id evita una FK entre apps con
    # migraciones incompatibles (y no rompe la base de datos de test).
    # Usa la propiedad `mensaje` para resolver el objeto cuando haga falta.
    mensaje_id = models.BigIntegerField(
        _("id del mensaje en bandeja"),
        null=True,
        blank=True,
    )

    recibido_en = models.DateTimeField(
        _("recibido en"),
        auto_now_add=True,
    )

    class Meta:
        db_table = "whatsapp_bot_evento"
        verbose_name = _("evento de WhatsApp")
        verbose_name_plural = _("eventos de WhatsApp")
        ordering = ["-recibido_en"]

    def __str__(self):
        return f"{self.get_tipo_mensaje_display()} — {self.numero} ({self.wamid})"

    @property
    def mensaje(self):
        """Resuelve el `MensajeWhatsApp` enlazado (o None). Import perezoso para
        no acoplar este módulo de soporte con la app de negocio."""
        if not self.mensaje_id:
            return None
        from apps.whatsapp.models import MensajeWhatsApp

        return MensajeWhatsApp.objects.filter(pk=self.mensaje_id).first()


class Conversacion(models.Model):
    """Estado del bot para un número de WhatsApp.

    Tabla de **soporte** (managed=True). El "cerebro" del bot es esta máquina de
    estados: según el estado, el orquestador decide si responde, si pregunta el
    apartamento, si espera un "sí" de confirmación, o si se calla porque la
    atiende una persona.
    """

    class Estado(models.TextChoices):
        BOT_ACTIVO = "bot_activo", _("Bot activo")
        PIDIENDO_APARTAMENTO = "pidiendo_apartamento", _("Pidiendo apartamento")
        PIDIENDO_SALSAS = "pidiendo_salsas", _("Pidiendo salsas")
        PIDIENDO_SABORES = "pidiendo_sabores", _("Pidiendo sabores")
        PIDIENDO_METODO_PAGO = "pidiendo_metodo_pago", _("Pidiendo medio de pago")
        ESPERANDO_CONFIRMACION = "esperando_confirmacion", _("Esperando confirmación")
        CONFIRMANDO_CANCELACION = "confirmando_cancelacion", _("Confirmando cancelación")
        ESPERA_HUMANO = "espera_humano", _("En espera de una persona")

    numero = models.CharField(_("número"), max_length=30, unique=True)

    estado = models.CharField(
        _("estado"),
        max_length=30,
        choices=Estado.choices,
        default=Estado.BOT_ACTIVO,
    )

    # Referencias "blandas" a tablas de negocio / auth (managed=False o con
    # migraciones propias). Se guarda solo el id; ver propiedades de abajo.
    cliente_id = models.BigIntegerField(_("id de cliente"), null=True, blank=True)
    # True si una persona enlazó el chat con el cliente desde el panel. Ese
    # enlace es de fiar para mostrarle su cuenta aunque escriba con usuario (@)
    # y sin número; el que hace el bot por el apartamento que escriben, no.
    cliente_confirmado = models.BooleanField(
        _("cliente confirmado por el personal"), default=False
    )
    tomada_por_id = models.BigIntegerField(
        _("id del usuario que la tomó"), null=True, blank=True
    )
    # Quién escribe desde este número: un apartamento puede tener varios números
    # (mismo cliente, misma cuenta). El perfil lo manda WhatsApp; el contacto lo
    # escribe el personal desde el chat y manda sobre el perfil.
    nombre_perfil = models.CharField(_("nombre de perfil de WhatsApp"), max_length=80, blank=True)
    nombre_contacto = models.CharField(_("nombre del contacto"), max_length=80, blank=True)

    contador_baja_confianza = models.PositiveSmallIntegerField(
        _("veces seguidas con baja confianza"), default=0
    )

    # Límite de mensajes por ventana de tiempo (Fase 5) — evita que un número
    # sature al bot (y el gasto de IA) mandando muchos mensajes seguidos.
    ventana_iniciada_en = models.DateTimeField(
        _("ventana de límite iniciada en"), null=True, blank=True
    )
    mensajes_en_ventana = models.PositiveSmallIntegerField(
        _("mensajes en la ventana actual"), default=0
    )
    aviso_limite_enviado = models.BooleanField(
        _("ya se avisó el límite en esta ventana"), default=False
    )
    # Ley 1581 de 2012: cuándo se le informó a este número la política de
    # datos. Sirve de prueba de la autorización (el cliente sigue escribiendo
    # después de recibir el aviso) y evita repetirlo en cada conversación.
    aviso_privacidad_en = models.DateTimeField(
        _("aviso de privacidad enviado en"), null=True, blank=True
    )

    ultimo_mensaje_en = models.DateTimeField(
        _("último mensaje del cliente"), null=True, blank=True
    )
    creada_en = models.DateTimeField(_("creada en"), auto_now_add=True)
    actualizada_en = models.DateTimeField(_("actualizada en"), auto_now=True)

    class Meta:
        db_table = "whatsapp_bot_conversacion"
        verbose_name = _("conversación de WhatsApp")
        verbose_name_plural = _("conversaciones de WhatsApp")
        ordering = ["-actualizada_en"]

    def __str__(self):
        return f"{self.numero} ({self.get_estado_display()})"

    @property
    def bot_calla(self) -> bool:
        """True cuando el bot NO debe responder (lo atiende una persona)."""
        return self.estado == self.Estado.ESPERA_HUMANO

    @property
    def cliente(self):
        if not self.cliente_id:
            return None
        from apps.clientes.models import Cliente

        return Cliente.objects.filter(pk=self.cliente_id).first()

    @property
    def nombre_quien_escribe(self) -> str:
        return self.nombre_contacto or self.nombre_perfil

    @property
    def etiqueta(self) -> str:
        """Cómo se le nombra al personal: «1424 · Ana»; "" si no se sabe nada."""
        cliente = self.cliente
        nombre = cliente.nombre_o_referencia if cliente else ""
        contacto = self.nombre_quien_escribe
        if nombre and contacto and contacto.casefold() != nombre.casefold():
            return f"{nombre} · {contacto}"
        return nombre or contacto

    @property
    def tomada_por(self):
        if not self.tomada_por_id:
            return None
        from apps.usuarios.models import Usuario

        return Usuario.objects.filter(pk=self.tomada_por_id).first()


class Envio(models.Model):
    """Cola de mensajes salientes hacia WhatsApp, con reintentos.

    El worker toma las filas `pendiente` cuyo `proximo_intento_en` ya pasó, las
    envía por la API de WAHA y las marca `enviado` o `error`. Así un fallo de
    red no pierde el mensaje ni bloquea el bucle.
    """

    class Estado(models.TextChoices):
        PENDIENTE = "pendiente", _("Pendiente")
        ENVIADO = "enviado", _("Enviado")
        ERROR = "error", _("Error")

    class TipoMensaje(models.TextChoices):
        # Se guardan con el mismo valor que `MensajeWhatsApp.Tipo` para poder
        # pasarlo directo a `registrar_mensaje` al confirmar el envío.
        AUTOMATICO = "automatico", _("Automático (bot)")
        SALIENTE = "saliente", _("Saliente (persona)")

    class Formato(models.TextChoices):
        TEXTO = "texto", _("Texto")
        IMAGEN = "imagen", _("Imagen")

    numero = models.CharField(_("número"), max_length=30)
    texto = models.TextField(_("texto"), blank=True)

    formato = models.CharField(
        _("formato"), max_length=10, choices=Formato.choices, default=Formato.TEXTO
    )
    imagen_url = models.URLField(
        _("URL de la imagen"), max_length=500, blank=True,
        help_text=_("Solo para formato «imagen»: URL pública que Meta descarga."),
    )

    tipo_mensaje = models.CharField(
        _("origen del mensaje"),
        max_length=20,
        choices=TipoMensaje.choices,
        default=TipoMensaje.AUTOMATICO,
    )

    estado = models.CharField(
        _("estado"),
        max_length=20,
        choices=Estado.choices,
        default=Estado.PENDIENTE,
    )
    intentos = models.PositiveSmallIntegerField(_("intentos"), default=0)
    error = models.TextField(_("último error"), blank=True)

    # Id de mensaje que devuelve WAHA al aceptar el envío. Nombre de campo
    # heredado de la integración anterior (Cloud API de Meta).
    wamid = models.CharField(_("ID de mensaje de Meta"), max_length=200, blank=True, db_index=True)

    class Ack(models.IntegerChoices):
        """Confirmación de entrega que WhatsApp reporta (evento `message.ack`
        de WAHA). Que WAHA acepte el envío NO es esto: aquí se ve si de verdad
        llegó."""
        ERROR = -1, _("Error")
        PENDIENTE = 0, _("Sin confirmar")
        SERVIDOR = 1, _("Enviado ✓")
        ENTREGADO = 2, _("Entregado ✓✓")
        LEIDO = 3, _("Leído")
        REPRODUCIDO = 4, _("Reproducido")

    # Null = WhatsApp aún no confirma nada (o el evento no está configurado).
    ack = models.SmallIntegerField(_("confirmación de entrega"), choices=Ack.choices, null=True, blank=True)
    ack_en = models.DateTimeField(_("confirmado en"), null=True, blank=True)
    # `MensajeWhatsApp` saliente que se registró en la bandeja al enviar.
    mensaje_id = models.BigIntegerField(_("id del mensaje en bandeja"), null=True, blank=True)

    proximo_intento_en = models.DateTimeField(
        _("próximo intento en"), null=True, blank=True
    )
    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)
    enviado_en = models.DateTimeField(_("enviado en"), null=True, blank=True)

    class Meta:
        db_table = "whatsapp_bot_envio"
        verbose_name = _("envío de WhatsApp")
        verbose_name_plural = _("envíos de WhatsApp")
        ordering = ["creado_en"]
        indexes = [
            models.Index(fields=["estado", "proximo_intento_en"]),
        ]

    def __str__(self):
        return f"{self.numero} — {self.get_estado_display()} ({self.intentos} intentos)"


class Franja(models.Model):
    """Bloque de servicio del día (desayuno, almuerzo, comida rápida).

    Tabla de **soporte** (managed=True). Define el horario y los días en que se
    presta el servicio, y de dónde sale el contenido:

    - ``menu``   → el bot arma el mensaje con el `MenuDia` de la fecha.
    - ``imagen`` → el bot envía una imagen fija (desayunos, comidas rápidas).

    Todo lo decide el restaurante: se configura desde el Django Admin.
    """

    DIAS = [
        ("0", _("Lunes")),
        ("1", _("Martes")),
        ("2", _("Miércoles")),
        ("3", _("Jueves")),
        ("4", _("Viernes")),
        ("5", _("Sábado")),
        ("6", _("Domingo")),
    ]

    class Tipo(models.TextChoices):
        MENU = "menu", _("Menú por campos (el bot arma el mensaje)")
        IMAGEN = "imagen", _("Imagen fija")

    nombre = models.CharField(_("nombre"), max_length=60)
    clave = models.SlugField(
        _("clave"), max_length=30, unique=True,
        help_text=_("Identificador interno. Se genera del nombre; no hace falta tocarlo."),
    )

    # Días en que aplica, como dígitos 0-6 (0 = lunes, igual que datetime.weekday()).
    dias = models.CharField(
        _("días"),
        max_length=7,
        default="0123456",
        help_text=_("Dígitos 0-6 (0 = lunes). Por defecto, todos los días."),
    )
    hora_inicio = models.TimeField(_("hora de inicio"))
    hora_fin = models.TimeField(_("hora de fin"))
    # Algunos días cierran a otra hora (comidas rápidas: lun–jue hasta las 8 pm,
    # vie–dom hasta las 10 pm) sin tener que crear otra franja.
    hora_fin_alterna = models.TimeField(
        _("otra hora de fin"), null=True, blank=True,
        help_text=_("Opcional: hora de cierre distinta para los días que marques abajo."),
    )
    dias_hora_fin_alterna = models.CharField(
        _("días con la otra hora de fin"), max_length=7, blank=True, default="",
        help_text=_("Dígitos 0-6 (0 = lunes)."),
    )
    cierra_festivos = models.BooleanField(
        _("no atiende festivos"), default=False,
        help_text=_("Los festivos de Colombia (incluidos los que se pasan al lunes) esta franja no abre."),
    )
    hora_domicilios = models.TimeField(
        _("hora de domicilios"),
        null=True, blank=True,
        help_text=_("Desde qué hora salen los domicilios. Vacío = no se menciona."),
    )

    tipo = models.CharField(
        _("tipo de contenido"), max_length=10, choices=Tipo.choices, default=Tipo.MENU
    )
    imagen = models.ImageField(
        _("imagen"),
        upload_to="whatsapp/franjas/",
        blank=True,
        null=True,
        help_text=_("Súbela desde aquí (sirve desde la tablet o el celular). Tiene prioridad sobre la ruta de abajo."),
    )
    imagen_ruta = models.CharField(
        _("ruta de la imagen (avanzado)"),
        max_length=200,
        blank=True,
        help_text=_("Alternativa a subir el archivo: ruta bajo static/, ej: img/menu/desayunos.jpg"),
    )
    mensaje_imagen = models.CharField(
        _("texto que acompaña la imagen"), max_length=300, blank=True
    )

    # Textos fijos del mensaje de menú (para tipo «menu»).
    encabezado = models.TextField(
        _("encabezado del mensaje"),
        blank=True,
        help_text=_("Saludo y línea de domicilios. Va antes de los menús."),
    )
    especiales_nota = models.TextField(
        _("nota de los especiales"),
        blank=True,
        help_text=_("Ej: «Acompañados de papa a la francesa, arroz y jugo»."),
    )
    nota_pie = models.TextField(
        _("nota al pie"),
        blank=True,
        help_text=_("Ej: datos de pago por Nequi. Va al final del mensaje."),
    )

    salsas = models.CharField(
        _("salsas disponibles"),
        max_length=300,
        blank=True,
        default="Tomate, Mayonesa, Rosada, Mostaza, BBQ, Piña, Tártara",
        help_text=_("Separadas por coma. El bot las ofrece para los productos que «llevan salsas»."),
    )
    complementaria = models.BooleanField(
        _("se vende junto con las demás franjas"),
        default=False,
        help_text=_(
            "Para productos de todo el día (ej. helados): en su horario se suman a "
            "lo que esté vigente, en vez de reemplazarlo."
        ),
    )
    activa = models.BooleanField(_("activa"), default=True)
    orden = models.PositiveSmallIntegerField(
        _("orden"),
        default=0,
        help_text=_("Si dos franjas se solapan, gana la de menor orden."),
    )

    class Meta:
        db_table = "whatsapp_bot_franja"
        verbose_name = _("franja de servicio")
        verbose_name_plural = _("franjas de servicio")
        ordering = ["orden", "hora_inicio"]

    def __str__(self):
        return f"{self.nombre} ({self.hora_inicio:%H:%M}–{self.hora_fin:%H:%M})"

    def aplica_dia(self, weekday_int: int) -> bool:
        return str(weekday_int) in (self.dias or "")

    def aplica_fecha(self, fecha) -> bool:
        """¿Atiende esa fecha según su horario normal? (días + festivos; los
        «abrir/cerrar hoy» puntuales se miran aparte y mandan sobre esto)."""
        if self.cierra_festivos and es_festivo(fecha):
            return False
        return self.aplica_dia(fecha.weekday())

    def hora_fin_dia(self, dia):
        """Hora de cierre de ese día (la normal o la otra). `dia` es una fecha o
        el día de la semana (0 = lunes). Un festivo cierra como el domingo: el
        lunes festivo las comidas rápidas van hasta las 10 pm, no hasta las 8."""
        if isinstance(dia, int):
            weekday_int = dia
        else:
            weekday_int = 6 if es_festivo(dia) else dia.weekday()
        if self.hora_fin_alterna and str(weekday_int) in (self.dias_hora_fin_alterna or ""):
            return self.hora_fin_alterna
        return self.hora_fin

    @property
    def hora_fin_mas_tarde(self):
        """La más tardía de las dos horas de cierre, contando desde el inicio
        (para los reportes por franja, que no distinguen días)."""
        if not self.hora_fin_alterna:
            return self.hora_fin

        def desde_inicio(t):
            minutos = t.hour * 60 + t.minute - (self.hora_inicio.hour * 60 + self.hora_inicio.minute)
            return minutos % (24 * 60)

        return max(self.hora_fin, self.hora_fin_alterna, key=desde_inicio)

    @property
    def dias_alterna_texto(self) -> str:
        """Solo los días que de verdad se atienden: una otra hora en un día sin
        servicio no abre la franja, así que tampoco se le anuncia al cliente."""
        nombres = {c: str(n) for c, n in self.DIAS}
        return ", ".join(
            nombres[c] for c in "0123456"
            if c in (self.dias_hora_fin_alterna or "") and c in (self.dias or "")
        )

    @property
    def cruza_medianoche(self) -> bool:
        return self.hora_inicio > self.hora_fin

    @property
    def es_menu(self) -> bool:
        return self.tipo == self.Tipo.MENU

    @property
    def dias_texto(self) -> str:
        nombres = {c: str(n) for c, n in self.DIAS}
        activos = [nombres[c] for c in "0123456" if c in (self.dias or "")]
        if len(activos) == 7:
            return str(_("todos los días"))
        return ", ".join(activos)

    @property
    def lista_salsas(self) -> list[str]:
        return [x.strip() for x in (self.salsas or "").split(",") if x.strip()]

    @property
    def tiene_imagen(self) -> bool:
        return bool(self.imagen) or bool(self.imagen_ruta)


class Sabor(models.Model):
    """Sabor de una franja (ej. helados): fresa, mora, chocolate…

    Tabla de **soporte** (managed=True). `disponible` es el interruptor del día:
    el bot solo ofrece y acepta los disponibles. El pedido guarda el sabor como
    texto en las observaciones, así que borrar un sabor no toca el historial.
    """

    franja = models.ForeignKey(
        Franja, on_delete=models.CASCADE, related_name="sabores", verbose_name=_("franja")
    )
    nombre = models.CharField(_("nombre"), max_length=40)
    disponible = models.BooleanField(_("disponible"), default=True)
    orden = models.PositiveSmallIntegerField(_("orden"), default=0)

    class Meta:
        db_table = "whatsapp_bot_sabor"
        verbose_name = _("sabor")
        verbose_name_plural = _("sabores")
        ordering = ["orden", "nombre"]
        constraints = [
            models.UniqueConstraint(
                fields=["franja", "nombre"], name="whatsapp_bot_sabor_unico_por_franja"
            )
        ]

    def __str__(self):
        return f"{self.nombre} ({self.franja.nombre})"


class ItemMenu(models.Model):
    """Un «renglón» del menú de una franja: Menú 1, Menú 2, Sopa sola, Menú 3…

    Tabla de **soporte** (managed=True). Cada ítem está enlazado a un `Producto`
    del catálogo (referencia blanda `producto_id`): el precio se edita en un solo
    sitio y queda igual en los dos. El texto de cada día vive en `MenuDia`.
    """

    franja = models.ForeignKey(
        Franja,
        on_delete=models.CASCADE,
        related_name="items_menu",
        verbose_name=_("franja"),
    )
    nombre = models.CharField(_("nombre"), max_length=40, help_text=_("Ej: «Menú 1», «Sopa sola»."))
    precio = models.DecimalField(
        _("precio"),
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text=_("Se guarda también en el producto del catálogo."),
    )
    # Referencia blanda al `producto` (tabla de negocio, managed=False).
    producto_id = models.BigIntegerField(_("id del producto"), null=True, blank=True)

    opcional = models.BooleanField(
        _("opcional"),
        default=False,
        help_text=_("Si se marca, por defecto NO se incluye cada día (ej. la sopa sola)."),
    )
    lleva_salsas = models.BooleanField(
        _("lleva salsas"),
        default=False,
        help_text=_("Si se marca, el bot pregunta con qué salsas al pedirlo."),
    )
    lleva_sabores = models.BooleanField(
        _("lleva sabores"),
        default=False,
        help_text=_("Si se marca, el bot pide un sabor por unidad (de los sabores disponibles de la franja)."),
    )
    adicional = models.BooleanField(
        _("adicional"),
        default=False,
        help_text=_(
            "Solo en franjas de menú (almuerzo): se vende aparte, siempre al precio de "
            "Productos (ej. huevo, porción de arroz). No va en «Menú de hoy»."
        ),
    )
    orden = models.PositiveSmallIntegerField(_("orden"), default=0)
    activo = models.BooleanField(_("activo"), default=True)
    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)

    class Meta:
        db_table = "whatsapp_bot_item_menu"
        verbose_name = _("ítem del menú")
        verbose_name_plural = _("ítems del menú")
        ordering = ["orden", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["franja", "nombre"], name="whatsapp_bot_item_menu_unico"
            )
        ]

    def __str__(self):
        return f"{self.franja.nombre} · {self.nombre}"

    @property
    def producto(self):
        if not self.producto_id:
            return None
        from apps.productos.models import Producto

        return Producto.objects.filter(pk=self.producto_id).first()


def id_producto(valor) -> int | None:
    """El id de un producto como número; None si viene vacío o no es un número."""
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


class MenuDia(models.Model):
    """El menú de una fecha para una franja de tipo «menu» (el almuerzo).

    Tabla de **soporte** (managed=True). Es lo que se llena cada mañana desde la
    pantalla «Menú de hoy». Los precios viven aquí (cambian según el día), no en
    `producto`.
    """

    class Estado(models.TextChoices):
        BORRADOR = "borrador", _("Borrador")
        PUBLICADO = "publicado", _("Publicado")
        AGOTADO = "agotado", _("Agotado")

    fecha = models.DateField(_("fecha"))
    franja = models.ForeignKey(
        Franja,
        on_delete=models.CASCADE,
        related_name="menus_dia",
        verbose_name=_("franja"),
    )

    # Contenido de cada ítem para esta fecha, indexado por `ItemMenu.pk` (como
    # string, que es como JSON guarda las claves):
    #   {"12": {"texto": "Frijoles\nArroz\nJugo", "incluir": true}, ...}
    # El precio y el título salen del `ItemMenu` (y su producto), no de aquí.
    contenido = models.JSONField(_("contenido por ítem"), default=dict, blank=True)

    hora_domicilios = models.TimeField(
        _("hora de domicilios (hoy)"),
        null=True, blank=True,
        help_text=_("Solo si hoy cambia respecto al horario normal de la franja."),
    )

    # Especiales de hoy (categoría «Especiales» del catálogo). Se guarda una copia
    # del nombre y el precio + el enlace blando al producto:
    #   [{"nombre": "Pechuga asada", "precio": 24000, "producto_id": 23}, ...]
    especiales = models.JSONField(_("especiales"), default=list, blank=True)

    nota_dia = models.TextField(
        _("nota del día"), blank=True, help_text=_("Aviso puntual, ej: «Hoy sin plátano».")
    )

    estado = models.CharField(
        _("estado"), max_length=15, choices=Estado.choices, default=Estado.BORRADOR
    )

    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)
    actualizado_en = models.DateTimeField(_("actualizado en"), auto_now=True)

    class Meta:
        db_table = "whatsapp_bot_menu_dia"
        verbose_name = _("menú del día")
        verbose_name_plural = _("menús del día")
        ordering = ["-fecha"]
        constraints = [
            models.UniqueConstraint(
                fields=["fecha", "franja"], name="whatsapp_bot_menu_dia_unico_por_franja"
            )
        ]

    def __str__(self):
        return f"{self.franja.nombre} {self.fecha} ({self.get_estado_display()})"

    @property
    def esta_publicado(self) -> bool:
        return self.estado == self.Estado.PUBLICADO

    @property
    def especiales_limpios(self) -> list[dict]:
        """Los especiales con nombre y su producto como número. El formulario los
        guardaba como texto («51»), y así nunca coincidían con los ids de Productos."""
        limpios = []
        for especial in self.especiales or []:
            if (especial.get("nombre") or "").strip():
                limpios.append({**especial, "producto_id": id_producto(especial.get("producto_id"))})
        return limpios

    @property
    def hora_domicilios_efectiva(self):
        """La del día si se fijó; si no, la de la franja."""
        return self.hora_domicilios or self.franja.hora_domicilios

    def contenido_item(self, item) -> dict:
        """Los datos de hoy para un `ItemMenu` (texto + si se incluye)."""
        datos = (self.contenido or {}).get(str(item.pk)) or {}
        return {
            "texto": (datos.get("texto") or "").strip(),
            "incluir": datos.get("incluir", not item.opcional),
        }

    def bloques(self) -> list[dict]:
        """`[{titulo, texto, precio}]` de los ítems que van hoy, en orden."""
        salida = []
        for item in self.franja.items_menu.filter(activo=True, adicional=False).order_by("orden", "id"):
            hoy = self.contenido_item(item)
            if not hoy["incluir"]:
                continue
            salida.append(
                {"titulo": item.nombre, "texto": hoy["texto"], "precio": item.precio,
                 "producto_id": item.producto_id}
            )
        return salida


class ProductoAgotadoDia(models.Model):
    """Un producto que se acabó un día concreto («Se acabó hoy»).

    Tabla de **soporte** (managed=True). Solo existe fila para lo agotado, y va por
    fecha: al día siguiente el producto vuelve a venderse sin hacer nada. No toca
    `producto.disponible`, que es para lo que deja de venderse hasta nuevo aviso.
    """

    fecha = models.DateField(_("fecha"))
    # Referencia blanda a `producto`, como en `ItemMenu`.
    producto_id = models.BigIntegerField(_("id del producto"))
    marcado_por_id = models.BigIntegerField(_("id del usuario que lo marcó"), null=True, blank=True)
    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)

    class Meta:
        db_table = "whatsapp_bot_producto_agotado_dia"
        verbose_name = _("producto agotado por día")
        verbose_name_plural = _("productos agotados por día")
        ordering = ["-fecha", "producto_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["fecha", "producto_id"], name="whatsapp_bot_agotado_unico_por_dia"
            )
        ]

    def __str__(self):
        return f"Producto {self.producto_id} agotado el {self.fecha}"


class IngredienteAgotadoDia(models.Model):
    """Un ingrediente que se acabó un día concreto («se acabó la carne»).

    Tabla de **soporte** (managed=True), como `ProductoAgotadoDia`: va por fecha y al
    día siguiente vuelve solo. Va por franja: la carne desmechada de comidas rápidas
    no es la de los almuerzos. El bot no vende lo de esa franja que lo lleva (la arepa
    rellena de carne) y no lo ofrece entre las opciones de un producto.
    """

    fecha = models.DateField(_("fecha"))
    franja = models.ForeignKey(
        Franja,
        on_delete=models.CASCADE,
        null=True,
        related_name="ingredientes_agotados",
        verbose_name=_("franja"),
    )
    nombre = models.CharField(_("ingrediente"), max_length=40)
    marcado_por_id = models.BigIntegerField(_("id del usuario que lo marcó"), null=True, blank=True)
    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)

    class Meta:
        db_table = "whatsapp_bot_ingrediente_agotado_dia"
        verbose_name = _("ingrediente agotado por día")
        verbose_name_plural = _("ingredientes agotados por día")
        ordering = ["-fecha", "nombre"]
        constraints = [
            models.UniqueConstraint(
                fields=["fecha", "franja", "nombre"], name="whatsapp_bot_ingrediente_unico_por_dia"
            )
        ]

    def __str__(self):
        return f"{self.nombre} agotado el {self.fecha}"


class AjusteFranjaDia(models.Model):
    """Abre o cierra una franja un día concreto, fuera de su horario normal.

    Solo existe fila cuando hay una excepción: si no hay `AjusteFranjaDia` para
    (fecha, franja), rige `Franja.dias`.
    """

    fecha = models.DateField(_("fecha"))
    franja = models.ForeignKey(
        Franja, on_delete=models.CASCADE, related_name="ajustes_dia", verbose_name=_("franja")
    )
    abierta = models.BooleanField(_("abierta ese día"))
    nota = models.CharField(_("nota"), max_length=200, blank=True)
    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)

    class Meta:
        db_table = "whatsapp_bot_ajuste_franja_dia"
        verbose_name = _("ajuste de franja por día")
        verbose_name_plural = _("ajustes de franja por día")
        ordering = ["-fecha"]
        constraints = [
            models.UniqueConstraint(
                fields=["fecha", "franja"], name="whatsapp_bot_ajuste_unico_por_franja"
            )
        ]

    def __str__(self):
        estado = "abierta" if self.abierta else "cerrada"
        return f"{self.franja.nombre} {self.fecha}: {estado}"


def unidades_con_adicion(item: dict) -> int:
    """Cuántas unidades de esta línea del borrador llevan la adición (`adicion_id`).
    `reparto` solo está si no son todas: [[cantidad, nota, lleva], …]."""
    cantidad = int(item.get("cantidad") or 0)
    if not item.get("adicion_id"):
        return 0
    if item.get("reparto"):
        return min(cantidad, sum(n for n, _nota, lleva in item["reparto"] if lleva))
    return cantidad


def subtotal_item(item: dict):
    """Lo que cuesta una línea del borrador, con su adición."""
    from decimal import Decimal

    subtotal = Decimal(str(item.get("precio_unitario") or 0)) * int(item.get("cantidad") or 0)
    return subtotal + Decimal(str(item.get("adicion_precio") or 0)) * unidades_con_adicion(item)


class BorradorPedido(models.Model):
    """Pedido que el bot está armando con un cliente, antes de confirmarlo.

    Tabla de **soporte** (managed=True). Vive mientras la conversación pasa por
    `pidiendo_apartamento` / `esperando_confirmacion`. Al confirmar, se crea el
    `Pedido` real vía `crear_pedido(origen=WHATSAPP)` — esta tabla nunca
    reemplaza esa lógica, solo junta los datos mientras se arma.
    """

    class Estado(models.TextChoices):
        ARMANDO = "armando", _("Armando")
        ESPERANDO_APARTAMENTO = "esperando_apartamento", _("Esperando apartamento")
        ESPERANDO_SALSAS = "esperando_salsas", _("Esperando salsas")
        ESPERANDO_SABORES = "esperando_sabores", _("Esperando sabores")
        ESPERANDO_METODO_PAGO = "esperando_metodo_pago", _("Esperando medio de pago")
        ESPERANDO_CONFIRMACION = "esperando_confirmacion", _("Esperando confirmación")
        CONFIRMADO = "confirmado", _("Confirmado")
        CANCELADO = "cancelado", _("Cancelado")

    conversacion = models.ForeignKey(
        Conversacion, on_delete=models.CASCADE, related_name="borradores",
        verbose_name=_("conversación"),
    )

    # Referencia blanda: puede no haber cliente todavía (falta el apartamento).
    cliente_id = models.BigIntegerField(_("id de cliente"), null=True, blank=True)

    # [{"producto_id": int, "nombre": str, "cantidad": int,
    #   "precio_unitario": "14000.00", "observaciones": str,
    #   "lleva_salsas": bool, "salsas_ok": bool,
    #   "lleva_sabores": bool, "franja_id": int, "sabores_ok": bool}, ...]
    # Con una adición en la misma línea (el huevo del caldo): "adicion_id",
    # "adicion_precio" y "reparto" (ver `unidades_con_adicion`).
    items = models.JSONField(_("ítems"), default=list, blank=True)

    # Referencia blanda a `metodo_pago`: el medio que eligió el cliente; al
    # confirmar pasa a `pedido.metodo_pago_id`.
    metodo_pago_id = models.BigIntegerField(_("id del medio de pago"), null=True, blank=True)

    observaciones = models.TextField(_("observaciones"), blank=True)

    estado = models.CharField(
        _("estado"), max_length=25, choices=Estado.choices, default=Estado.ARMANDO
    )

    # Referencia blanda: se completa al confirmar.
    pedido_id = models.BigIntegerField(_("id del pedido creado"), null=True, blank=True)

    # Recordatorio de comprobante (Nequi/Daviplata/transferencia): se repite
    # cada 15 min; esta marca es la última vez que se evaluó.
    recordatorio_comprobante_en = models.DateTimeField(
        _("recordatorio de comprobante enviado en"), null=True, blank=True
    )

    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)
    actualizado_en = models.DateTimeField(_("actualizado en"), auto_now=True)

    class Meta:
        db_table = "whatsapp_bot_borrador"
        verbose_name = _("borrador de pedido")
        verbose_name_plural = _("borradores de pedido")
        ordering = ["-creado_en"]

    def __str__(self):
        return f"Borrador de {self.conversacion.numero} ({self.get_estado_display()})"

    @property
    def esta_abierto(self) -> bool:
        return self.estado in (
            self.Estado.ARMANDO,
            self.Estado.ESPERANDO_APARTAMENTO,
            self.Estado.ESPERANDO_SALSAS,
            self.Estado.ESPERANDO_SABORES,
            self.Estado.ESPERANDO_METODO_PAGO,
            self.Estado.ESPERANDO_CONFIRMACION,
        )

    @property
    def total(self):
        from decimal import Decimal

        total = Decimal("0")
        for item in self.items or []:
            try:
                total += subtotal_item(item)
            except (TypeError, ValueError, ArithmeticError):
                continue
        return total

    @property
    def cliente(self):
        if not self.cliente_id:
            return None
        from apps.clientes.models import Cliente

        return Cliente.objects.filter(pk=self.cliente_id).first()


class PagoReportado(models.Model):
    """Un cliente avisó por chat que ya pagó. Queda pendiente hasta que una
    persona lo verifique y lo registre con los servicios de `apps.pagos`."""

    class Estado(models.TextChoices):
        PENDIENTE = "pendiente", _("Pendiente")
        VERIFICADO = "verificado", _("Verificado")
        RECHAZADO = "rechazado", _("Rechazado")

    conversacion = models.ForeignKey(
        Conversacion, on_delete=models.CASCADE, related_name="pagos_reportados",
        verbose_name=_("conversación"),
    )

    # Referencias blandas a tablas de negocio.
    cliente_id = models.BigIntegerField(_("id de cliente"), null=True, blank=True)
    pedido_id = models.BigIntegerField(_("id del pedido"), null=True, blank=True)
    metodo_pago_id = models.BigIntegerField(_("id del método de pago"), null=True, blank=True)

    metodo_texto = models.CharField(
        _("método (según el cliente)"), max_length=60, blank=True,
        help_text=_("Lo que dijo el cliente; por si no coincidió con ningún método del catálogo."),
    )
    valor = models.DecimalField(
        _("valor reportado"), max_digits=12, decimal_places=2, null=True, blank=True
    )
    mensaje_cliente = models.TextField(_("mensaje del cliente"), blank=True)

    estado = models.CharField(
        _("estado"), max_length=15, choices=Estado.choices, default=Estado.PENDIENTE
    )

    # Referencia blanda: el `Pago` real, una vez verificado.
    pago_id = models.BigIntegerField(_("id del pago registrado"), null=True, blank=True)
    verificado_por_id = models.BigIntegerField(_("verificado por"), null=True, blank=True)
    verificado_en = models.DateTimeField(_("verificado en"), null=True, blank=True)
    nota_verificacion = models.CharField(_("nota de verificación"), max_length=200, blank=True)
    # Lo que el cliente pagó de más y no se pudo aplicar ni al pedido ni a su
    # cuenta (la base no admite saldo a favor): el personal lo resuelve a mano.
    sobrante = models.DecimalField(
        _("sobrante sin aplicar"), max_digits=12, decimal_places=2, null=True, blank=True
    )

    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)

    class Meta:
        db_table = "whatsapp_bot_pago_reportado"
        verbose_name = _("pago reportado")
        verbose_name_plural = _("pagos reportados")
        ordering = ["-creado_en"]

    def __str__(self):
        return f"Pago reportado {self.conversacion.numero} — {self.get_estado_display()}"

    @property
    def es_comprobante_imagen(self) -> bool:
        """Lo creó una imagen o un archivo del cliente (si trae valor, lo leyó la IA)."""
        return self.mensaje_cliente.startswith("[Comprobante enviado como")

    @property
    def cliente(self):
        if not self.cliente_id:
            return None
        from apps.clientes.models import Cliente

        return Cliente.objects.filter(pk=self.cliente_id).first()

    @property
    def pedido(self):
        if not self.pedido_id:
            return None
        from apps.pedidos.models import Pedido

        return Pedido.objects.filter(pk=self.pedido_id).first()


class LlamadaIA(models.Model):
    """Registro de cada llamada al intérprete de IA — auditoría y costos.

    Tabla de **soporte** (managed=True). No participa en la lógica del bot;
    solo queda como bitácora.
    """

    conversacion = models.ForeignKey(
        Conversacion, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="llamadas_ia", verbose_name=_("conversación"),
    )
    numero = models.CharField(_("número"), max_length=30, blank=True)
    texto_entrada = models.TextField(_("texto del cliente"), blank=True)
    modelo = models.CharField(_("modelo"), max_length=60, blank=True)
    intencion = models.CharField(_("intención detectada"), max_length=30, blank=True)
    respuesta_cruda = models.JSONField(_("respuesta"), default=dict, blank=True)
    tokens_entrada = models.PositiveIntegerField(_("tokens de entrada"), null=True, blank=True)
    tokens_salida = models.PositiveIntegerField(_("tokens de salida"), null=True, blank=True)
    duracion_ms = models.PositiveIntegerField(_("duración (ms)"), null=True, blank=True)
    exito = models.BooleanField(_("éxito"), default=True)
    error = models.TextField(_("error"), blank=True)
    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)

    class Meta:
        db_table = "whatsapp_bot_llamada_ia"
        verbose_name = _("llamada a la IA")
        verbose_name_plural = _("llamadas a la IA")
        ordering = ["-creado_en"]

    def __str__(self):
        return f"{self.creado_en:%d/%m %H:%M} · {self.numero} · {self.intencion or '—'}"


class AjusteRecordatorio(models.Model):
    """Configuración del recordatorio automático de saldo (una sola fila, pk=1).

    Tabla de **soporte** (managed=True). Los días 1 y 15 de cada mes el worker
    les recuerda el saldo a los clientes con cuenta acumulada, solo si una
    persona de gestión lo encendió desde «Recordar saldos».
    """

    activo = models.BooleanField(_("recordatorio automático encendido"), default=False)
    cuerpo = models.TextField(_("texto del recordatorio automático"), blank=True)
    actualizado_en = models.DateTimeField(_("actualizado en"), auto_now=True)

    class Meta:
        db_table = "whatsapp_bot_ajuste_recordatorio"
        verbose_name = _("ajuste del recordatorio automático")
        verbose_name_plural = _("ajustes del recordatorio automático")

    def __str__(self):
        return "Recordatorio automático: " + ("encendido" if self.activo else "apagado")

    @classmethod
    def actual(cls) -> "AjusteRecordatorio":
        return cls.objects.get_or_create(pk=1)[0]


class AjusteBot(models.Model):
    """Interruptor general del bot (una sola fila, pk=1; sin fila = encendido).

    Tabla de **soporte** (managed=True). Se cambia desde «Métricas» cuando el bot
    no está funcionando bien y los pedidos se toman a mano.
    """

    activo = models.BooleanField(_("bot encendido"), default=True)
    cambiado_por_id = models.BigIntegerField(_("id del usuario que lo cambió"), null=True, blank=True)
    actualizado_en = models.DateTimeField(_("actualizado en"), auto_now=True)

    class Meta:
        db_table = "whatsapp_bot_ajuste_bot"
        verbose_name = _("ajuste del bot")
        verbose_name_plural = _("ajustes del bot")

    def __str__(self):
        return "Bot: " + ("encendido" if self.activo else "apagado")

    @classmethod
    def actual(cls) -> "AjusteBot":
        """Sin escribir en la base: se consulta en cada carga de la página."""
        return cls.objects.filter(pk=1).first() or cls()

    @property
    def cambiado_por(self):
        if not self.cambiado_por_id:
            return None
        from apps.usuarios.models import Usuario

        return Usuario.objects.filter(pk=self.cambiado_por_id).first()
