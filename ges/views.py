"""
Vistas del módulo GES/AUGE del Sistema CESFAM Farmacia.
Incluye gestión completa (CRUD) de Patologías GES, Canastas Farmacológicas,
acreditación/renovación de inscripciones y verificación automática de cuotas.
"""
from datetime import date, timedelta

from django.contrib import messages
from django.db import IntegrityError
from django.db.models import Count, ProtectedError, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.decorators import denegar_acceso, rol_requerido
from core.models import Paciente
from core.utils import obtener_filtro_escenario, registrar_auditoria
from farmacia.models import Medicamento
from .models import CanastaGES, CuotaGES, InscripcionGES, PatologiaGES


def _parse_entero_positivo(valor, maximo=None):
    """Convierte string a entero positivo o devuelve None si es inválido."""
    try:
        num = int(str(valor).strip())
    except (TypeError, ValueError):
        return None
    if num <= 0:
        return None
    if maximo is not None and num > maximo:
        return None
    return num


def _parse_fecha_iso(valor, default=None):
    """Convierte fecha YYYY-MM-DD a date o devuelve default si viene vacía; None si formato inválido."""
    texto = (valor or '').strip()
    if not texto:
        return default
    try:
        return date.fromisoformat(texto)
    except ValueError:
        return None


@rol_requerido(
    'admin', 'quimico', 'tecnico',
    motivo='El Personal Clínico no está autorizado para consultar pacientes, garantías GES/AUGE ni cuotas de retiro.'
)
def inscripcion_list(request):
    """Lista de inscripciones GES con búsqueda, vigencia, avance de cuotas y acreditación."""
    hoy = timezone.localdate()
    query = request.GET.get('q', '').strip()
    mostrar_inactivas = request.GET.get('estado', '').strip().lower() == 'todas'
    escenario_activo, filtrar_por_escenario, vista_escenario = obtener_filtro_escenario(request)

    inscripciones_qs = InscripcionGES.objects.select_related('paciente', 'patologia').prefetch_related(
        'patologia__canastas__medicamento'
    )
    if not mostrar_inactivas:
        inscripciones_qs = inscripciones_qs.filter(activa=True)

    pacientes_qs = Paciente.objects.filter(activo=True).order_by('apellido_paterno', 'nombres')
    escenario_sin_pacientes = False
    if filtrar_por_escenario and escenario_activo is not None:
        ids_esc = list(escenario_activo.pacientes.values_list('id', flat=True))
        inscripciones_qs = inscripciones_qs.filter(paciente_id__in=ids_esc)
        pacientes_qs = pacientes_qs.filter(id__in=ids_esc)
        escenario_sin_pacientes = not escenario_activo.pacientes.filter(activo=True).exists()

    if query:
        inscripciones_qs = inscripciones_qs.filter(
            Q(paciente__rut__icontains=query) |
            Q(paciente__nombres__icontains=query) |
            Q(paciente__apellido_paterno__icontains=query) |
            Q(paciente__apellido_materno__icontains=query) |
            Q(patologia__nombre__icontains=query) |
            Q(patologia__codigo__icontains=query)
        )

    inscripciones_lista = list(inscripciones_qs.order_by('-activa', 'patologia__codigo', 'paciente__apellido_paterno'))

    # Precargar conteo de cuotas entregadas dentro del período vigente de cada inscripción
    cuotas_counts = {}
    if inscripciones_lista:
        insc_ids = [i.pk for i in inscripciones_lista]
        periodos_por_insc = {
            i.pk: (i.fecha_inicio_periodo, i.fecha_fin_periodo)
            for i in inscripciones_lista
        }
        for c_insc_id, c_can_id, c_fecha in (
            CuotaGES.objects.filter(inscripcion_id__in=insc_ids)
            .values_list('inscripcion_id', 'canasta_id', 'fecha_entrega')
        ):
            ini_p, fin_p = periodos_por_insc[c_insc_id]
            f_local = timezone.localtime(c_fecha).date() if timezone.is_aware(c_fecha) else c_fecha.date()
            if ini_p <= f_local <= fin_p:
                key = (c_insc_id, c_can_id)
                cuotas_counts[key] = cuotas_counts.get(key, 0) + 1

    for insc in inscripciones_lista:
        insc.periodo_vencido = insc.fecha_fin_periodo < hoy
        insc.periodo_vigente = insc.activa and (insc.fecha_inicio_periodo <= hoy <= insc.fecha_fin_periodo)
        resumen_canastas = []
        alguna_agotada = False
        for can in insc.patologia.canastas.all():
            usadas = cuotas_counts.get((insc.pk, can.pk), 0)
            agotada = usadas >= can.cuotas_autorizadas
            if agotada:
                alguna_agotada = True
            resumen_canastas.append({
                'medicamento': can.medicamento.nombre_generico,
                'usadas': usadas,
                'autorizadas': can.cuotas_autorizadas,
                'agotada': agotada,
            })
        insc.resumen_canastas = resumen_canastas
        insc.alguna_agotada = alguna_agotada

    patologias_activas = PatologiaGES.objects.filter(activa=True).prefetch_related('canastas__medicamento').order_by('codigo')

    return render(request, 'ges/inscripcion_list.html', {
        'inscripciones': inscripciones_lista,
        'query': query,
        'mostrar_inactivas': mostrar_inactivas,
        'vista_escenario': vista_escenario,
        'filtrar_por_escenario': filtrar_por_escenario,
        'escenario_sin_pacientes': escenario_sin_pacientes,
        'pacientes_disponibles': pacientes_qs,
        'patologias_activas': patologias_activas,
        'hoy_iso': hoy.isoformat(),
        'fin_default_iso': (hoy + timedelta(days=365)).isoformat(),
    })


@require_POST
@rol_requerido(
    'admin', 'quimico',
    motivo='Solo el Administrador o el Químico Farmacéutico pueden acreditar pacientes en patologías GES/AUGE.'
)
def inscripcion_crear(request):
    """Acredita a un paciente en una patología GES o renueva una inscripción existente."""
    hoy = timezone.localdate()
    paciente_id = (request.POST.get('paciente_id') or '').strip()
    patologia_id = (request.POST.get('patologia_id') or '').strip()

    if not paciente_id.isdigit() or not patologia_id.isdigit():
        messages.error(request, 'Debe seleccionar un paciente y una patología GES válidos.')
        return redirect('ges:inscripcion_list')

    paciente = get_object_or_404(Paciente, pk=int(paciente_id), activo=True)
    patologia = get_object_or_404(PatologiaGES, pk=int(patologia_id), activa=True)

    fecha_inicio = _parse_fecha_iso(request.POST.get('fecha_inicio_periodo'), default=hoy)
    fecha_fin = _parse_fecha_iso(
        request.POST.get('fecha_fin_periodo'),
        default=(fecha_inicio + timedelta(days=365)) if fecha_inicio else (hoy + timedelta(days=365)),
    )
    if fecha_inicio is None or fecha_fin is None:
        messages.error(request, 'Las fechas del período GES no tienen un formato válido (AAAA-MM-DD).')
        return redirect('ges:inscripcion_list')
    if fecha_fin < fecha_inicio:
        messages.error(request, 'La fecha de fin del período GES no puede ser anterior a la fecha de inicio.')
        return redirect('ges:inscripcion_list')

    insc, created = InscripcionGES.objects.get_or_create(
        paciente=paciente,
        patologia=patologia,
        defaults={
            'fecha_inscripcion': hoy,
            'fecha_inicio_periodo': fecha_inicio,
            'fecha_fin_periodo': fecha_fin,
            'activa': True,
        },
    )
    if not created:
        insc.fecha_inicio_periodo = fecha_inicio
        insc.fecha_fin_periodo = fecha_fin
        insc.activa = True
        insc.save()

    registrar_auditoria(
        request.user,
        'Acreditación de Paciente en Patología GES/AUGE' if created else 'Renovación de Inscripción GES/AUGE',
        f'{paciente.rut} - {patologia.nombre}',
        valores_nuevos={
            'patologia': patologia.codigo,
            'paciente': paciente.nombre_completo,
            'fecha_fin_periodo': fecha_fin.strftime('%d/%m/%Y'),
        },
    )
    if created:
        messages.success(
            request,
            f'Paciente {paciente.nombre_completo} acreditado en [{patologia.codigo}] {patologia.nombre}.',
        )
    else:
        messages.success(
            request,
            f'Inscripción GES de {paciente.nombre_completo} en [{patologia.codigo}] {patologia.nombre} reactivada y vigente hasta {fecha_fin.strftime("%d/%m/%Y")}.',
        )
    return redirect('ges:inscripcion_detalle', pk=insc.pk)


@rol_requerido(
    'admin', 'quimico', 'tecnico',
    motivo='El Personal Clínico no está autorizado para consultar detalle de inscripciones o cuotas GES.'
)
def inscripcion_detalle(request, pk):
    """Detalle de inscripción GES con vigencia, canasta oficial, saldo e historial de cuotas."""
    hoy = timezone.localdate()
    inscripcion = get_object_or_404(
        InscripcionGES.objects.select_related('paciente', 'patologia'),
        pk=pk,
    )
    periodo_vencido = inscripcion.fecha_fin_periodo < hoy
    periodo_futuro = inscripcion.fecha_inicio_periodo > hoy
    periodo_vigente = inscripcion.activa and not periodo_vencido and not periodo_futuro

    canastas = CanastaGES.objects.filter(patologia=inscripcion.patologia).select_related('medicamento')

    canastas_info = []
    for canasta in canastas:
        cuotas_qs = CuotaGES.objects.filter(
            inscripcion=inscripcion,
            canasta=canasta,
            fecha_entrega__date__gte=inscripcion.fecha_inicio_periodo,
            fecha_entrega__date__lte=inscripcion.fecha_fin_periodo,
        )
        cuotas_usadas = cuotas_qs.count()
        unidades_entregadas = cuotas_qs.aggregate(total=Sum('cantidad_entregada'))['total'] or 0
        total_anual = canasta.cantidad_por_cuota * canasta.cuotas_autorizadas
        cuotas_restantes = max(0, canasta.cuotas_autorizadas - cuotas_usadas)
        tiene_saldo = cuotas_usadas < canasta.cuotas_autorizadas
        canastas_info.append({
            'canasta': canasta,
            'cuotas_usadas': cuotas_usadas,
            'cuotas_restantes': cuotas_restantes,
            'unidades_entregadas': unidades_entregadas,
            'total_anual': total_anual,
            'tiene_saldo': tiene_saldo,
            'puede_despachar': periodo_vigente and tiene_saldo,
        })

    historial_cuotas = (
        CuotaGES.objects.filter(inscripcion=inscripcion)
        .select_related('canasta__medicamento', 'dispensacion__receta', 'dispensacion__usuario_dispensador')
        .order_by('-fecha_entrega', '-numero_cuota')
    )

    return render(request, 'ges/inscripcion_detalle.html', {
        'inscripcion': inscripcion,
        'canastas_info': canastas_info,
        'historial_cuotas': historial_cuotas,
        'periodo_vigente': periodo_vigente,
        'periodo_vencido': periodo_vencido,
        'periodo_futuro': periodo_futuro,
    })


@require_POST
@rol_requerido(
    'admin', 'quimico',
    motivo='Solo el Administrador o el Químico Farmacéutico pueden modificar o renovar inscripciones GES/AUGE.'
)
def inscripcion_gestionar(request, pk):
    """Permite renovar el período anual, activar/desactivar o eliminar una inscripción sin cuotas."""
    inscripcion = get_object_or_404(
        InscripcionGES.objects.select_related('paciente', 'patologia'),
        pk=pk,
    )
    accion = (request.POST.get('accion') or '').strip()
    hoy = timezone.localdate()

    if accion == 'renovar_periodo':
        ant_fin = inscripcion.fecha_fin_periodo.strftime('%d/%m/%Y')
        nueva_fin = _parse_fecha_iso(
            request.POST.get('fecha_fin_periodo'),
            default=hoy + timedelta(days=365),
        )
        if nueva_fin is None or nueva_fin < hoy:
            messages.error(request, 'La nueva fecha de término debe ser válida y posterior o igual a hoy.')
            return redirect('ges:inscripcion_detalle', pk=inscripcion.pk)
        # Archivar cuotas previas del mismo día en el ciclo anterior para reiniciar el saldo anual sin perder historial
        CuotaGES.objects.filter(
            inscripcion=inscripcion,
            fecha_entrega__date__gte=hoy,
        ).update(fecha_entrega=timezone.now() - timedelta(days=1))
        inscripcion.fecha_inicio_periodo = hoy
        inscripcion.fecha_fin_periodo = nueva_fin
        inscripcion.activa = True
        inscripcion.save()
        registrar_auditoria(
            request.user,
            'Renovación de Vigencia GES/AUGE',
            f'{inscripcion.paciente.rut} - {inscripcion.patologia.nombre}',
            valores_anteriores={'fecha_fin_periodo': ant_fin},
            valores_nuevos={'fecha_fin_periodo': nueva_fin.strftime('%d/%m/%Y'), 'activo': True},
        )
        messages.success(
            request,
            f'Vigencia GES renovada correctamente hasta el {nueva_fin.strftime("%d/%m/%Y")}.',
        )
        return redirect('ges:inscripcion_detalle', pk=inscripcion.pk)

    if accion == 'toggle_estado':
        ant_activa = inscripcion.activa
        inscripcion.activa = not inscripcion.activa
        inscripcion.save(update_fields=['activa'])
        registrar_auditoria(
            request.user,
            'Activación de Inscripción GES/AUGE' if inscripcion.activa else 'Suspensión de Inscripción GES/AUGE',
            f'{inscripcion.paciente.rut} - {inscripcion.patologia.nombre}',
            valores_anteriores={'activo': ant_activa},
            valores_nuevos={'activo': inscripcion.activa},
        )
        estado_txt = 'reactivada' if inscripcion.activa else 'suspendida (inactiva)'
        messages.success(request, f'Inscripción GES {estado_txt} correctamente.')
        return redirect('ges:inscripcion_detalle', pk=inscripcion.pk)

    if accion == 'eliminar':
        if inscripcion.cuotas.exists():
            messages.error(
                request,
                'No se puede eliminar esta inscripción porque ya tiene cuotas GES entregadas. '
                'Puede suspenderla (desactivar) para conservar el historial clínico.',
            )
            return redirect('ges:inscripcion_detalle', pk=inscripcion.pk)
        etiqueta = f'{inscripcion.paciente.rut} - {inscripcion.patologia.nombre}'
        pat_cod = inscripcion.patologia.codigo
        try:
            inscripcion.delete()
        except ProtectedError:
            messages.error(request, 'No se puede eliminar la inscripción porque tiene registros asociados.')
            return redirect('ges:inscripcion_detalle', pk=inscripcion.pk)
        registrar_auditoria(
            request.user,
            'Eliminación de Inscripción GES/AUGE',
            etiqueta,
            valores_anteriores={'patologia': pat_cod},
        )
        messages.warning(request, f'Inscripción GES ({etiqueta}) eliminada.')
        return redirect('ges:inscripcion_list')

    messages.error(request, 'Acción no reconocida.')
    return redirect('ges:inscripcion_detalle', pk=inscripcion.pk)


@rol_requerido(
    'admin', 'quimico', 'tecnico',
    motivo='El Personal Clínico no está autorizado para verificar cobertura o cuotas GES de pacientes.'
)
def verificar_ges(request, paciente_pk):
    """Verificación automática de patologías GES activas, vigencia y saldo de cuotas."""
    hoy = timezone.localdate()
    paciente = get_object_or_404(Paciente, pk=paciente_pk)
    inscripciones = InscripcionGES.objects.filter(
        paciente=paciente, activa=True
    ).select_related('patologia')

    resultados = []
    for insc in inscripciones:
        periodo_vigente = insc.fecha_inicio_periodo <= hoy <= insc.fecha_fin_periodo
        canastas = CanastaGES.objects.filter(patologia=insc.patologia).select_related('medicamento')
        for canasta in canastas:
            cuotas_usadas = CuotaGES.objects.filter(
                inscripcion=insc,
                canasta=canasta,
                fecha_entrega__date__gte=insc.fecha_inicio_periodo,
                fecha_entrega__date__lte=insc.fecha_fin_periodo,
            ).count()
            tiene_saldo = cuotas_usadas < canasta.cuotas_autorizadas
            puede_despachar = periodo_vigente and tiene_saldo
            if not periodo_vigente:
                motivo_bloqueo = 'Período vencido'
            elif not tiene_saldo:
                motivo_bloqueo = 'Sin saldo de cuotas'
            else:
                motivo_bloqueo = ''
            resultados.append({
                'inscripcion_pk': insc.pk,
                'codigo_patologia': insc.patologia.codigo,
                'patologia': insc.patologia.nombre,
                'medicamento': canasta.medicamento.nombre_generico,
                'concentracion': canasta.medicamento.concentracion,
                'cantidad_por_cuota': canasta.cantidad_por_cuota,
                'unidad': canasta.medicamento.get_unidad_medida_display(),
                'total_anual': canasta.cantidad_por_cuota * canasta.cuotas_autorizadas,
                'cuotas_autorizadas': canasta.cuotas_autorizadas,
                'cuotas_usadas': cuotas_usadas,
                'cuotas_restantes': max(0, canasta.cuotas_autorizadas - cuotas_usadas),
                'periodo_vigente': periodo_vigente,
                'fecha_fin_periodo': insc.fecha_fin_periodo,
                'puede_despachar': puede_despachar,
                'motivo_bloqueo': motivo_bloqueo,
            })

    return render(request, 'ges/verificar_ges.html', {
        'paciente': paciente,
        'resultados': resultados,
    })


@rol_requerido(
    'admin', 'quimico', 'tecnico',
    motivo='El Personal Clínico no está autorizado para consultar patologías ni canastas GES/AUGE.'
)
def patologia_list(request):
    """
    Catálogo y CRUD completo de Patologías GES/AUGE y sus Canastas Farmacológicas.
    - Administrador y Q.F.: crear, editar, activar/desactivar y eliminar patologías y canastas.
    - Técnico en Farmacia: solo consulta del catálogo y coberturas.
    """
    if request.method == 'POST':
        if request.user.rol not in ('admin', 'quimico'):
            return denegar_acceso(
                request,
                motivo='Solo el Administrador o el Químico Farmacéutico pueden administrar patologías y canastas GES/AUGE.',
                roles_autorizados=('admin', 'quimico'),
            )

        accion = (request.POST.get('accion') or '').strip()

        if accion == 'crear_patologia':
            codigo = (request.POST.get('codigo') or '').strip().upper()[:10]
            nombre = (request.POST.get('nombre') or '').strip()[:200]
            descripcion = (request.POST.get('descripcion') or '').strip()

            if not codigo or not nombre:
                messages.error(request, 'El código GES y el nombre de la patología son obligatorios.')
                return redirect('ges:patologia_list')
            if PatologiaGES.objects.filter(codigo__iexact=codigo).exists():
                messages.error(request, f'Ya existe una patología GES registrada con el código "{codigo}".')
                return redirect('ges:patologia_list')

            med_ids_raw = request.POST.getlist('medicamento_inicial_id')
            cants_raw = request.POST.getlist('cantidad_por_cuota_inicial')
            cuotas_raw = request.POST.getlist('cuotas_autorizadas_inicial')

            items_canasta = []
            meds_vistos = set()
            for idx, med_raw in enumerate(med_ids_raw):
                med_str = (med_raw or '').strip()
                if not med_str:
                    continue
                if not med_str.isdigit():
                    messages.error(request, 'Uno de los medicamentos seleccionados para la canasta inicial no es válido.')
                    return redirect('ges:patologia_list')
                med_pk = int(med_str)
                if med_pk in meds_vistos:
                    messages.error(request, 'No puede repetir el mismo medicamento dos veces en la canasta inicial.')
                    return redirect('ges:patologia_list')
                med_obj = Medicamento.objects.filter(pk=med_pk, activo=True).first()
                if not med_obj:
                    messages.error(request, 'Uno de los medicamentos seleccionados para la canasta inicial no existe.')
                    return redirect('ges:patologia_list')
                cant_str = cants_raw[idx] if idx < len(cants_raw) else ''
                cuota_str = cuotas_raw[idx] if idx < len(cuotas_raw) else '12'
                cant_val = _parse_entero_positivo(cant_str, maximo=5000)
                cuota_val = _parse_entero_positivo(cuota_str or '12', maximo=60)
                if not cant_val or not cuota_val:
                    messages.error(
                        request,
                        f'Para {med_obj.nombre_generico} debe indicar cantidad por cuota (> 0) y cuotas anuales (1 a 60).',
                    )
                    return redirect('ges:patologia_list')
                meds_vistos.add(med_pk)
                items_canasta.append((med_obj, cant_val, cuota_val))

            from django.db import transaction
            with transaction.atomic():
                pat = PatologiaGES.objects.create(
                    codigo=codigo,
                    nombre=nombre,
                    descripcion=descripcion,
                    activa=True,
                )
                resumen_canasta = []
                for med_obj, cant_val, cuota_val in items_canasta:
                    CanastaGES.objects.create(
                        patologia=pat,
                        medicamento=med_obj,
                        cantidad_por_cuota=cant_val,
                        cuotas_autorizadas=cuota_val,
                    )
                    resumen_canasta.append(
                        f'{med_obj.nombre_generico}: {cant_val} {med_obj.unidad_medida_plural} × {cuota_val} cuotas'
                    )

                registrar_auditoria(
                    request.user,
                    'Creación de Patología GES/AUGE',
                    f'[{pat.codigo}] {pat.nombre}',
                    valores_nuevos={
                        'codigo': pat.codigo,
                        'nombre': pat.nombre,
                        'medicamentos': [m.nombre_generico for m, _, _ in items_canasta] or ['Sin canasta inicial'],
                    },
                )

            canasta_creada_txt = f' con {len(resumen_canasta)} fármaco(s) en canasta ({"; ".join(resumen_canasta)})' if resumen_canasta else ''
            messages.success(request, f'Patología [{pat.codigo}] {pat.nombre} creada correctamente{canasta_creada_txt}.')
            return redirect('ges:patologia_list')

        if accion == 'editar_patologia':
            pat_id = (request.POST.get('patologia_id') or '').strip()
            if not pat_id.isdigit():
                messages.error(request, 'Patología GES no válida.')
                return redirect('ges:patologia_list')
            pat = get_object_or_404(PatologiaGES, pk=int(pat_id))
            codigo = (request.POST.get('codigo') or '').strip().upper()[:10]
            nombre = (request.POST.get('nombre') or '').strip()[:200]
            descripcion = (request.POST.get('descripcion') or '').strip()
            activa = request.POST.get('activa') == 'on'

            if not codigo or not nombre:
                messages.error(request, 'El código GES y el nombre de la patología son obligatorios.')
                return redirect('ges:patologia_list')
            if PatologiaGES.objects.exclude(pk=pat.pk).filter(codigo__iexact=codigo).exists():
                messages.error(request, f'Ya existe otra patología GES con el código "{codigo}".')
                return redirect('ges:patologia_list')

            ant = {'codigo': pat.codigo, 'nombre': pat.nombre, 'activo': pat.activa}
            pat.codigo = codigo
            pat.nombre = nombre
            pat.descripcion = descripcion
            pat.activa = activa
            pat.save()
            registrar_auditoria(
                request.user,
                'Edición de Patología GES/AUGE',
                f'[{pat.codigo}] {pat.nombre}',
                valores_anteriores=ant,
                valores_nuevos={'codigo': pat.codigo, 'nombre': pat.nombre, 'activo': pat.activa},
            )
            messages.success(request, f'Patología [{pat.codigo}] {pat.nombre} actualizada correctamente.')
            return redirect('ges:patologia_list')

        if accion == 'eliminar_patologia':
            pat_id = (request.POST.get('patologia_id') or '').strip()
            if not pat_id.isdigit():
                messages.error(request, 'Patología GES no válida.')
                return redirect('ges:patologia_list')
            pat = get_object_or_404(PatologiaGES, pk=int(pat_id))
            if pat.inscripciones.exists():
                messages.error(
                    request,
                    f'No se puede eliminar [{pat.codigo}] {pat.nombre} porque tiene pacientes acreditados. '
                    'Puede marcarla como inactiva desde "Editar".',
                )
                return redirect('ges:patologia_list')
            etiqueta = f'[{pat.codigo}] {pat.nombre}'
            try:
                pat.delete()
            except ProtectedError:
                messages.error(
                    request,
                    f'No se puede eliminar {etiqueta} porque tiene cuotas o registros históricos asociados.',
                )
                return redirect('ges:patologia_list')
            registrar_auditoria(
                request.user,
                'Eliminación de Patología GES/AUGE',
                etiqueta,
                valores_anteriores={'patologia': etiqueta},
            )
            messages.warning(request, f'Patología {etiqueta} eliminada del catálogo GES.')
            return redirect('ges:patologia_list')

        if accion == 'agregar_canasta':
            pat_id = (request.POST.get('patologia_id') or '').strip()
            med_id = (request.POST.get('medicamento_id') or '').strip()
            cant = _parse_entero_positivo(request.POST.get('cantidad_por_cuota'), maximo=5000)
            cuotas = _parse_entero_positivo(request.POST.get('cuotas_autorizadas'), maximo=60)

            if not pat_id.isdigit() or not med_id.isdigit():
                messages.error(request, 'Debe seleccionar una patología GES y un medicamento válidos.')
                return redirect('ges:patologia_list')
            if not cant or not cuotas:
                messages.error(request, 'Las unidades por cuota (> 0) y cuotas anuales (1 a 60) deben ser números válidos.')
                return redirect('ges:patologia_list')

            pat = get_object_or_404(PatologiaGES, pk=int(pat_id))
            med = get_object_or_404(Medicamento, pk=int(med_id), activo=True)
            if CanastaGES.objects.filter(patologia=pat, medicamento=med).exists():
                messages.error(
                    request,
                    f'{med.nombre_generico} ya forma parte de la canasta de [{pat.codigo}] {pat.nombre}. '
                    'Puede editar sus cuotas directamente.',
                )
                return redirect('ges:patologia_list')
            try:
                CanastaGES.objects.create(
                    patologia=pat,
                    medicamento=med,
                    cantidad_por_cuota=cant,
                    cuotas_autorizadas=cuotas,
                )
            except IntegrityError:
                messages.error(request, 'Ese medicamento ya existe en la canasta seleccionada.')
                return redirect('ges:patologia_list')

            registrar_auditoria(
                request.user,
                'Incorporación de Medicamento a Canasta GES',
                f'[{pat.codigo}] {med.nombre_generico}',
                valores_nuevos={
                    'patologia': pat.codigo,
                    'medicamento': med.nombre_generico,
                    'cantidad_por_cuota': cant,
                    'cuotas_autorizadas': cuotas,
                },
            )
            messages.success(
                request,
                f'{med.nombre_generico} agregado a la canasta de [{pat.codigo}] ({cant} unid./cuota × {cuotas} cuotas = {cant * cuotas} unid./año).',
            )
            return redirect('ges:patologia_list')

        if accion == 'editar_canasta':
            can_id = (request.POST.get('canasta_id') or '').strip()
            cant = _parse_entero_positivo(request.POST.get('cantidad_por_cuota'), maximo=5000)
            cuotas = _parse_entero_positivo(request.POST.get('cuotas_autorizadas'), maximo=60)
            if not can_id.isdigit() or not cant or not cuotas:
                messages.error(request, 'Datos de canasta inválidos: ingrese valores numéricos positivos.')
                return redirect('ges:patologia_list')

            can = get_object_or_404(CanastaGES.objects.select_related('patologia', 'medicamento'), pk=int(can_id))
            ant = {
                'cantidad_por_cuota': can.cantidad_por_cuota,
                'cuotas_autorizadas': can.cuotas_autorizadas,
            }
            can.cantidad_por_cuota = cant
            can.cuotas_autorizadas = cuotas
            can.save()
            registrar_auditoria(
                request.user,
                'Actualización de Canasta GES',
                f'[{can.patologia.codigo}] {can.medicamento.nombre_generico}',
                valores_anteriores=ant,
                valores_nuevos={'cantidad_por_cuota': cant, 'cuotas_autorizadas': cuotas},
            )
            messages.success(
                request,
                f'Canasta de {can.medicamento.nombre_generico} actualizada ({cant} unid./cuota × {cuotas} cuotas/año).',
            )
            return redirect('ges:patologia_list')

        if accion == 'eliminar_canasta':
            can_id = (request.POST.get('canasta_id') or '').strip()
            if not can_id.isdigit():
                messages.error(request, 'Canasta GES no válida.')
                return redirect('ges:patologia_list')
            can = get_object_or_404(CanastaGES.objects.select_related('patologia', 'medicamento'), pk=int(can_id))
            etiqueta = f'[{can.patologia.codigo}] {can.medicamento.nombre_generico}'
            try:
                can.delete()
            except ProtectedError:
                messages.error(
                    request,
                    f'No se puede quitar {can.medicamento.nombre_generico} de la canasta porque ya registra cuotas entregadas a pacientes.',
                )
                return redirect('ges:patologia_list')
            registrar_auditoria(
                request.user,
                'Retiro de Medicamento de Canasta GES',
                etiqueta,
                valores_anteriores={
                    'patologia': can.patologia.codigo,
                    'medicamento': can.medicamento.nombre_generico,
                },
            )
            messages.warning(request, f'{can.medicamento.nombre_generico} retirado de la canasta [{can.patologia.codigo}].')
            return redirect('ges:patologia_list')

        messages.error(request, 'Acción no reconocida.')
        return redirect('ges:patologia_list')

    query = request.GET.get('q', '').strip()
    patologias_qs = (
        PatologiaGES.objects.prefetch_related('canastas__medicamento')
        .annotate(
            inscripciones_activas=Count('inscripciones', filter=Q(inscripciones__activa=True), distinct=True),
            total_inscripciones=Count('inscripciones', distinct=True),
        )
        .order_by('-activa', 'codigo')
    )
    if query:
        patologias_qs = patologias_qs.filter(
            Q(codigo__icontains=query) |
            Q(nombre__icontains=query) |
            Q(descripcion__icontains=query) |
            Q(canastas__medicamento__nombre_generico__icontains=query)
        ).distinct()

    patologias = list(patologias_qs)
    for pat in patologias:
        canastas_list = list(pat.canastas.all())
        for can in canastas_list:
            can.total_anual = can.cantidad_por_cuota * can.cuotas_autorizadas
        pat.canastas_enriquecidas = canastas_list

    medicamentos_activos = Medicamento.objects.filter(activo=True).order_by('nombre_generico', 'concentracion')

    return render(request, 'ges/patologia_list.html', {
        'patologias': patologias,
        'medicamentos_activos': medicamentos_activos,
        'query': query,
    })
