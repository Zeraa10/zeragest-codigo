"""
A qué negocio pertenece cada venta: el restaurante o las comidas rápidas.

Las comidas rápidas de viernes a domingo y festivos son un negocio aparte, con su
propio cierre, sus gastos y su reporte. Las de lunes a jueves son del restaurante.

Un pedido es de comidas rápidas si se hizo en uno de esos días, dentro del horario
de la franja de comidas rápidas; va completo, sin repartir por producto. Los pagos
siguen a su pedido: si lo de un viernes se paga el lunes, sigue siendo de comidas
rápidas. Los abonos a cuenta no tienen pedido, así que son del restaurante.
"""
from datetime import date, timedelta

from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from apps.whatsapp_bot.festivos import es_festivo, festivos_de

RESTAURANTE = "restaurante"
RAPIDAS = "rapidas"
OPCIONES = [(RESTAURANTE, _("Restaurante")), (RAPIDAS, _("Comidas rápidas"))]

CLAVE_FRANJA_RAPIDAS = "rapida"
VIERNES = 4
# `week_day` de Django: domingo = 1 … sábado = 7.
VIE_SAB_DOM = (6, 7, 1)
PRIMER_ANIO_DE_DATOS = 2026


def otro_negocio(negocio: str) -> str:
    return RESTAURANTE if negocio == RAPIDAS else RAPIDAS


def negocio_valido(valor) -> str:
    """El negocio de un parámetro de la página; si no es válido, el restaurante."""
    return RAPIDAS if valor == RAPIDAS else RESTAURANTE


def es_dia_de_rapidas(dia: date) -> bool:
    return dia.weekday() >= VIERNES or es_festivo(dia)


def periodo_fin_de_semana(dia: date) -> tuple[date, date]:
    """El fin de semana de `dia` (o el último que pasó), de viernes a domingo,
    con los festivos pegados a él (lunes festivo, jueves santo)."""
    desde = dia - timedelta(days=(dia.weekday() - VIERNES) % 7)
    hasta = desde + timedelta(days=2)
    while es_festivo(desde - timedelta(days=1)):
        desde -= timedelta(days=1)
    while es_festivo(hasta + timedelta(days=1)):
        hasta += timedelta(days=1)
    return desde, hasta


def _q_horario(franja, campo: str) -> Q:
    """Con la hora de cierre más tardía: vie–dom cierra más tarde que entre semana."""
    hora = f"{campo}__time"
    fin = franja.hora_fin_mas_tarde
    if franja.hora_inicio > fin:  # cruza la medianoche
        return Q(**{f"{hora}__gte": franja.hora_inicio}) | Q(**{f"{hora}__lt": fin})
    return Q(**{f"{hora}__gte": franja.hora_inicio, f"{hora}__lt": fin})


def q_pedido_rapidas(campo: str = "fecha") -> Q:
    """Filtro sobre la fecha del pedido: viernes a domingo o festivo, en el
    horario de comidas rápidas. Sin esa franja, ningún pedido cumple."""
    from apps.whatsapp_bot.models import Franja

    franja = Franja.objects.filter(clave=CLAVE_FRANJA_RAPIDAS).first()
    if franja is None:
        return Q(pk__in=[])
    festivos = [
        festivo
        for anio in range(PRIMER_ANIO_DE_DATOS, date.today().year + 1)
        for festivo in festivos_de(anio)
    ]
    dias = Q(**{f"{campo}__week_day__in": VIE_SAB_DOM}) | Q(**{f"{campo}__date__in": festivos})
    return dias & _q_horario(franja, campo)


def de_negocio(consulta, negocio: str, campo: str = "pedido_id"):
    """Deja en `consulta` solo lo de ese negocio; `campo` es el id del pedido
    (`pk` en Pedido). Lo que no tiene pedido, como un abono, es del restaurante."""
    from apps.pedidos.models import Pedido

    ids = Pedido.objects.filter(q_pedido_rapidas()).values("pk")
    filtro = {f"{campo}__in": ids}
    return consulta.filter(**filtro) if negocio == RAPIDAS else consulta.exclude(**filtro)
