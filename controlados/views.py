"""
Vistas del módulo de Medicamentos Controlados del Sistema CESFAM Farmacia.
Libro Oficial Digital de Estupefacientes y Psicotrópicos con conciliación de saldos y alertas de descuadre.
"""
import logging
import pyotp
from django.contrib import messages
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.views.decorators.http import require_POST

from .models import LibroControlados
from farmacia.models import Medicamento, Lote, MovimientoStock
from dispensacion.models import Receta
from core.models import Paciente
from core.utils import registrar_auditoria, limpiar_firma_base64
from core.decorators import rol_requerido

logger = logging.getLogger(__name__)


@rol_requerido(
    'quimico',
    motivo='Exclusivo Químico Farmacéutico: Solo el Director Técnico puede consultar, gestionar y firmar el Libro Oficial de Medicamentos Controlados.'
)
def libro(request):
    """Vista del Libro Oficial Digital de Controlados y monitor de cuadratura de saldos."""
    registros = LibroControlados.objects.all().select_related(
        'medicamento', 'lote', 'receta', 'paciente', 'quimico_responsable'
    ).order_by('-folio')[:100]

    medicamentos_controlados = Medicamento.objects.filter(
        es_controlado=True, activo=True
    ).prefetch_related('lotes')

    # Conciliación entre el último saldo foliado en el libro y el stock físico en lotes
    lotes_controlados = list(
        Lote.objects.filter(
            medicamento__es_controlado=True, activo=True, en_cuarentena=False
        ).select_related('medicamento', 'ubicacion').order_by('medicamento__nombre_generico', 'fecha_vencimiento')
    )

    conciliacion_lotes = []
    alertas_descuadre = []
    for lote in lotes_controlados:
        ultimo_asiento = LibroControlados.objects.filter(lote=lote).order_by('-folio').first()
        saldo_libro = ultimo_asiento.saldo_posterior if ultimo_asiento else lote.cantidad_actual
        diferencia = lote.cantidad_actual - saldo_libro
        item_conciliacion = {
            'lote': lote,
            'medicamento': lote.medicamento,
            'saldo_libro': saldo_libro,
            'stock_fisico': lote.cantidad_actual,
            'diferencia': diferencia,
            'cuadrado': diferencia == 0,
            'ultimo_folio': ultimo_asiento.folio if ultimo_asiento else None,
        }
        conciliacion_lotes.append(item_conciliacion)
        if diferencia != 0:
            alertas_descuadre.append(item_conciliacion)

    pacientes = Paciente.objects.filter(activo=True)
    recetas_controladas = Receta.objects.filter(tipo__in=['cheque', 'retenida']).select_related('paciente')[:30]

    return render(request, 'controlados/libro.html', {
        'registros': registros,
        'medicamentos_controlados': medicamentos_controlados,
        'lotes_controlados': lotes_controlados,
        'conciliacion_lotes': conciliacion_lotes,
        'alertas_descuadre': alertas_descuadre,
        'pacientes': pacientes,
        'recetas_controladas': recetas_controladas,
    })


@rol_requerido(
    'quimico',
    motivo='Exclusivo Químico Farmacéutico: Solo el Químico Farmacéutico puede asentar y firmar movimientos en el Libro de Controlados.'
)
@transaction.atomic
def registro_controlado(request):
    """Registrar movimiento foliado en el Libro de Controlados con bloqueo de fila y PIN de autorización."""
    if request.method == 'POST':
        pin_ingresado = request.POST.get('pin_2fa', '').strip()
        pin_valido = False

        if not request.user.pin_seguridad and not request.user.totp_secret:
            messages.error(
                request,
                'Su cuenta Q.F. no tiene un PIN de seguridad configurado. Solicite al Administrador definirlo en Gestión de Usuarios.'
            )
            return redirect('controlados:libro')

        if pin_ingresado and request.user.pin_seguridad:
            from django.contrib.auth.hashers import check_password
            pin_valido = check_password(pin_ingresado, request.user.pin_seguridad)
        if not pin_valido and pin_ingresado and request.user.totp_secret:
            totp = pyotp.TOTP(request.user.totp_secret)
            pin_valido = totp.verify(pin_ingresado)

        if not pin_valido:
            messages.error(request, 'El código o PIN de autorización ingresado es incorrecto. Operación cancelada.')
            return redirect('controlados:libro')

        try:
            with transaction.atomic():
                lote_raw = (request.POST.get('lote') or '').strip()
                if not lote_raw.isdigit():
                    raise ValueError('Debe seleccionar un lote válido de medicamento controlado.')
                try:
                    lote = Lote.objects.select_for_update().select_related('medicamento', 'ubicacion').get(pk=int(lote_raw))
                except Lote.DoesNotExist:
                    raise ValueError('El lote seleccionado no existe.')

                medicamento = lote.medicamento
                if not medicamento.es_controlado:
                    raise ValueError('El lote seleccionado no corresponde a un medicamento controlado (D.S. 404/405).')
                if not lote.activo or lote.en_cuarentena:
                    raise ValueError(f'El lote {lote.numero_lote} se encuentra inactivo o en cuarentena y no admite movimientos.')

                med_post = (request.POST.get('medicamento') or '').strip()
                if med_post and str(lote.medicamento_id) != med_post:
                    raise ValueError('El lote seleccionado no corresponde al medicamento controlado elegido.')

                tipo = (request.POST.get('tipo_movimiento') or '').strip()
                tipos_validos = dict(LibroControlados.TipoMovimiento.choices)
                if tipo not in tipos_validos:
                    raise ValueError('El tipo de movimiento seleccionado no es válido.')

                try:
                    cantidad = int(request.POST.get('cantidad', 0) or 0)
                except (TypeError, ValueError):
                    raise ValueError('La cantidad debe ser un número entero mayor a cero.')

                if cantidad <= 0:
                    raise ValueError('La cantidad del movimiento debe ser mayor a cero.')

                saldo_anterior = lote.cantidad_actual
                if tipo in ('ingreso', 'devolucion'):
                    lote.cantidad_actual += cantidad
                    saldo_posterior = lote.cantidad_actual
                    tipo_kardex = MovimientoStock.TipoMovimiento.INGRESO
                    variacion = cantidad
                else:
                    if lote.esta_vencido and tipo == 'egreso':
                        raise ValueError(f'El lote {lote.numero_lote} se encuentra vencido y no puede ser dispensado.')
                    if cantidad > lote.cantidad_actual:
                        raise ValueError(f'Stock insuficiente en el lote {lote.numero_lote} ({lote.cantidad_actual} disponibles).')
                    lote.cantidad_actual -= cantidad
                    saldo_posterior = lote.cantidad_actual
                    tipo_kardex = (
                        MovimientoStock.TipoMovimiento.EGRESO_MERMA
                        if tipo == 'merma'
                        else MovimientoStock.TipoMovimiento.EGRESO_DISPENSACION
                    )
                    variacion = -cantidad

                lote.save()

                paciente_obj = None
                pac_raw = (request.POST.get('paciente') or '').strip()
                if pac_raw.isdigit():
                    paciente_obj = Paciente.objects.filter(pk=int(pac_raw)).first()

                receta_obj = None
                rec_raw = (request.POST.get('receta') or '').strip()
                if rec_raw.isdigit():
                    receta_obj = Receta.objects.filter(pk=int(rec_raw)).first()

                obs = request.POST.get('observaciones', '').strip()

                firma_qf = limpiar_firma_base64(request.POST.get('firma_digital', ''))
                registro = LibroControlados.objects.create(
                    folio=LibroControlados.siguiente_folio(),
                    medicamento=medicamento,
                    lote=lote,
                    tipo_movimiento=tipo,
                    cantidad=cantidad,
                    saldo_anterior=saldo_anterior,
                    saldo_posterior=saldo_posterior,
                    paciente=paciente_obj,
                    receta=receta_obj,
                    quimico_responsable=request.user,
                    verificacion_2fa=True,
                    firma_qf=firma_qf,
                    observaciones=obs,
                )

                MovimientoStock.objects.create(
                    lote=lote,
                    tipo=tipo_kardex,
                    cantidad=variacion,
                    cantidad_anterior=saldo_anterior,
                    cantidad_posterior=saldo_posterior,
                    motivo=f'Libro de Controlados Folio #{registro.folio}: {obs or registro.get_tipo_movimiento_display()}',
                    usuario=request.user,
                    ubicacion_origen=lote.ubicacion if variacion < 0 else None,
                    ubicacion_destino=lote.ubicacion if variacion > 0 else None,
                )

                registrar_auditoria(
                    request.user,
                    f'Movimiento en Libro de Controlados ({registro.get_tipo_movimiento_display()})',
                    f'Folio #{registro.folio} - {medicamento.nombre_generico}',
                    valores_anteriores={'saldo': saldo_anterior},
                    valores_nuevos={'saldo': saldo_posterior, 'cantidad': cantidad, 'lote': lote.numero_lote},
                )

                messages.success(request, f'Movimiento asentado correctamente con Folio #{registro.folio}.')
        except ValueError as ve:
            messages.error(request, str(ve))
        except Exception:
            logger.exception('Error inesperado al registrar movimiento en Libro de Controlados')
            messages.error(request, 'No se pudo registrar el movimiento en el Libro de Controlados. Verifique los datos e intente nuevamente.')

    return redirect('controlados:libro')


@rol_requerido(
    'quimico',
    motivo='Solo el Químico Farmacéutico está autorizado para verificar el PIN de medicamentos controlados.'
)
@require_POST
def verificar_2fa(request):
    """Verificación de PIN de autorización del Químico Farmacéutico (solo POST)."""
    pin = (request.POST.get('pin') or '').strip()
    valido = False

    if pin and request.user.pin_seguridad:
        from django.contrib.auth.hashers import check_password
        valido = check_password(pin, request.user.pin_seguridad)
    if not valido and pin and request.user.totp_secret:
        totp = pyotp.TOTP(request.user.totp_secret)
        valido = totp.verify(pin)

    return JsonResponse({'valido': valido})
