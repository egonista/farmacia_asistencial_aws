"""
Context processors globales para inyectar datos en todos los templates.
"""
from datetime import date
from django.conf import settings


def global_context(request):
    """Inyecta variables globales en todos los templates."""
    modo_sim = bool(getattr(settings, 'MODO_SIMULACION_DOCENTE', False))
    context = {
        'proyecto_nombre': 'Sistema de Gestión Farmacia CESFAM',
        'proyecto_version': '1.0.0',
        'proyecto_autores': 'Egon Muñoz Muttel & Renato Suazo Burgos',
        'proyecto_institucion': 'INACAP - Proyecto Integrado 2026',
        'anio_actual': date.today().year,
        'modo_simulacion_docente': modo_sim,
    }
    if request.user.is_authenticated:
        try:
            from core.models import EscenarioSimulacion
            esc_act = EscenarioSimulacion.obtener_activo()
            context['escenario_activo'] = esc_act
            context['escenario_version'] = (
                esc_act.actualizado_en.isoformat() if esc_act and esc_act.actualizado_en else 'none'
            )
        except Exception:
            context['escenario_activo'] = None
            context['escenario_version'] = 'none'
        try:
            context['usuario_rol'] = request.user.get_rol_display()
            context['usuario_nombre_completo'] = request.user.get_full_name()
            context['mostrar_cambio_rapido'] = modo_sim
        except Exception:
            context['mostrar_cambio_rapido'] = modo_sim
        try:
            from core.models import AlertaSistema
            qs_alertas = AlertaSistema.objects.filter(leida=False)
            if getattr(request.user, 'rol', None) == 'clinico':
                qs_alertas = qs_alertas.filter(tipo='carro_clinico')
            context['alertas_no_leidas_count'] = qs_alertas.count()
            context['alertas_no_leidas'] = list(qs_alertas[:8])
        except Exception:
            context['alertas_no_leidas_count'] = 0
            context['alertas_no_leidas'] = []
    else:
        context['escenario_activo'] = None
        context['escenario_version'] = 'none'
        context['mostrar_cambio_rapido'] = False
        context['alertas_no_leidas_count'] = 0
        context['alertas_no_leidas'] = []
    return context
