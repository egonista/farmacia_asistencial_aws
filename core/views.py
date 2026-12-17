"""
Vistas del módulo Core del Sistema CESFAM Farmacia.
Dashboard, autenticación, gestión de pacientes.
"""
import csv
import io
import json
import logging
import os
import re
import secrets
import unicodedata
import zipfile
from datetime import date, timedelta
from urllib.parse import parse_qs, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Count, ProtectedError, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from .models import (
    SeccionCurso, Paciente, MedicoPrescriptor, Usuario, AuditoriaInmutable, AlertaSistema, EscenarioSimulacion
)
from .utils import (
    validar_rut,
    formatear_rut,
    limpiar_rut,
    registrar_auditoria,
    obtener_rol_efectivo,
    obtener_filtro_escenario,
    generar_rut_unico_paciente,
)
from .decorators import rol_requerido, denegar_acceso
from farmacia.models import Medicamento, Lote
from dispensacion.models import Dispensacion, Receta
from carros_clinicos.models import CarroClinico

logger = logging.getLogger(__name__)


def login_view(request):
    """Vista de inicio de sesión (acepta username o correo institucional + acceso rápido en presentación)."""
    if request.user.is_authenticated:
        return redirect('core:dashboard')

    mostrar_acceso_rapido = bool(getattr(settings, 'MODO_SIMULACION_DOCENTE', False))

    if request.method == 'POST':
        acceso_rapido_rol = request.POST.get('acceso_rapido_rol', '').strip()
        if acceso_rapido_rol and mostrar_acceso_rapido:
            mapa_demo = {
                'admin': 'admin',
                'quimico': 'qf_suazo',
                'tecnico': 'tecnico_alvarez',
                'clinico': 'enfermera_gonzalez',
            }
            uname_demo = mapa_demo.get(acceso_rapido_rol)
            user = Usuario.objects.filter(username=uname_demo, is_active=True).first() if uname_demo else None
        else:
            identificador = request.POST.get('username', '').strip()
            password = request.POST.get('password', '')
            user = authenticate(request, username=identificador, password=password)
            if user is None and '@' in identificador:
                u_obj = Usuario.objects.filter(email__iexact=identificador).first()
                if u_obj:
                    user = authenticate(request, username=u_obj.username, password=password)
        if user is not None:
            login(request, user)
            request.session['rol_simulado'] = user.rol
            if user.rol == Usuario.Rol.ADMINISTRADOR:
                request.session['is_real_admin'] = True
                request.session['original_admin_id'] = user.pk
            else:
                request.session['is_real_admin'] = False
                request.session.pop('original_admin_id', None)
            registrar_auditoria(
                user,
                'Inicio de Sesión Exitoso',
                f'Sesión RBAC ({user.get_rol_display()})',
                valores_nuevos={'username': user.username, 'rol': user.rol}
            )
            messages.success(request, f'¡Bienvenido/a, {user.get_full_name()} ({user.get_rol_display()})!')
            return redirect('core:dashboard')
        else:
            cuenta_inactiva = False
            if not acceso_rapido_rol and identificador and password:
                cand = Usuario.objects.filter(
                    Q(username__iexact=identificador) | Q(email__iexact=identificador)
                ).first()
                if cand and not cand.is_active and cand.check_password(password):
                    cuenta_inactiva = True
            if cuenta_inactiva:
                messages.error(request, 'Esta cuenta se encuentra desactivada. Contacte al Administrador (Docente).')
            else:
                messages.error(request, 'Credenciales inválidas. Verifique usuario y contraseña.')

    return render(request, 'registration/login.html', {
        'mostrar_acceso_rapido': mostrar_acceso_rapido,
    })


def simular_rol(request, rol_key):
    """
    Selector rápido de 1-Clic para alternar entre los 4 perfiles sanitarios durante la simulación.
    Exige siempre sesión autenticada (nunca permite acceso anónimo directo).
    - Por defecto (MODO_SIMULACION_DOCENTE=False): deshabilitado para todos los roles (403),
      exigiendo autenticación real por cada cuenta.
    - Si MODO_SIMULACION_DOCENTE=True en .env: permite cambiar entre roles a usuarios autenticados.
    """
    if not request.user.is_authenticated:
        return redirect('core:login')

    modo_libre = bool(getattr(settings, 'MODO_SIMULACION_DOCENTE', False))
    if not modo_libre:
        return denegar_acceso(
            request,
            motivo='El cambio rápido de rol se encuentra deshabilitado por política de seguridad. Inicie sesión con las credenciales reales de cada cuenta.',
            roles_autorizados=()
        )

    orig_admin_id = request.session.get('original_admin_id')
    era_admin = (
        request.session.get('is_real_admin') is True
        or (request.user.is_authenticated and request.user.rol == Usuario.Rol.ADMINISTRADOR)
    )

    mapa_roles = {
        'admin': 'admin',
        'quimico': 'qf_suazo',
        'tecnico': 'tecnico_alvarez',
        'clinico': 'enfermera_gonzalez',
    }
    username = mapa_roles.get(rol_key)
    if username:
        user = Usuario.objects.filter(username=username).first()
        if user:
            login(request, user)
            request.session['rol_simulado'] = user.rol
            if era_admin or user.rol == Usuario.Rol.ADMINISTRADOR:
                request.session['is_real_admin'] = True
                if orig_admin_id:
                    request.session['original_admin_id'] = orig_admin_id
            if user.rol != Usuario.Rol.ADMINISTRADOR:
                messages.info(
                    request,
                    f'Vista de simulación activa: {user.get_full_name()} — Perfil: {user.get_rol_display()}'
                )
    return redirect('core:dashboard')


def logout_view(request):
    """Cierra la sesión del usuario limpiando cualquier variable de simulación de rol."""
    if request.method == 'POST':
        for key in ('rol_simulado', 'is_real_admin', 'original_admin_id'):
            request.session.pop(key, None)
        logout(request)
        messages.info(request, 'Sesión cerrada correctamente.')
    return redirect('core:login')


def _clasificar_evento_auditoria(accion_texto):
    """Clasifica un evento de bitácora en bloqueo 403, operación exitosa o acción válida."""
    texto = (accion_texto or '').lower()
    if '403' in texto or 'acceso denegado' in texto or 'intento bloqueado' in texto:
        return 'bloqueo', '403 Bloqueado'
    if any(k in texto for k in (
        'dispensación', 'autorización', 'visación', 'recepción',
        'reposición', 'ingreso', 'asiento', 'consumo', 'registro'
    )):
        return 'exito', 'Operación OK'
    return 'valida', 'Acción Válida'


def _filtrar_auditoria_para_rol(queryset, rol_usuario):
    """
    Aplica visibilidad por rol sobre AuditoriaInmutable:
    - Administrador: acceso completo (incluye bloqueos 403, respaldos BD y gestión administrativa).
    - Químico Farmacéutico: excluye por completo eventos de ADMIN y eventos de seguridad/sistema
      (403, /simular-rol/, /admin-panel/, usuarios/secciones, escenarios, respaldos BD, logins),
      mostrando únicamente actividad operativa farmacéutica y clínica de su supervisión.
    """
    if rol_usuario == Usuario.Rol.ADMINISTRADOR:
        return queryset

    qs = queryset.exclude(
        Q(rol=Usuario.Rol.ADMINISTRADOR) |
        Q(usuario__rol=Usuario.Rol.ADMINISTRADOR) |
        Q(usuario_username__iexact='admin')
    ).exclude(
        Q(accion__icontains='403') |
        Q(accion__icontains='acceso denegado') |
        Q(accion__icontains='intento bloqueado') |
        Q(accion__icontains='cambio rápido de rol') |
        Q(accion__icontains='simular') |
        Q(entidad_afectada__icontains='/simular-rol/') |
        Q(entidad_afectada__icontains='/admin-panel/') |
        Q(entidad_afectada__icontains='/usuarios/') |
        Q(accion__icontains='escenario') |
        Q(entidad_afectada__icontains='escenario') |
        Q(accion__icontains='usuario') |
        Q(accion__icontains='sección') |
        Q(accion__icontains='importación masiva') |
        Q(accion__icontains='acción masiva') |
        Q(accion__icontains='respaldo') |
        Q(entidad_afectada__icontains='respaldo') |
        Q(accion__icontains='inicio de sesión') |
        Q(accion__icontains='cierre de sesión') |
        Q(accion__startswith='POST ') |
        Q(accion__startswith='PUT ') |
        Q(accion__startswith='PATCH ') |
        Q(accion__startswith='DELETE ')
    )

    operativo_q = (
        Q(accion__icontains='dispensación') |
        Q(accion__icontains='receta') |
        Q(accion__icontains='controlado') |
        Q(accion__icontains='traspaso') |
        Q(accion__icontains='lote') |
        Q(accion__icontains='cuarentena') |
        Q(accion__icontains='cenabast') |
        Q(accion__icontains='orden') |
        Q(accion__icontains='remesa') |
        Q(accion__icontains='abastecimiento') |
        Q(accion__icontains='visación') |
        Q(accion__icontains='recepción') |
        Q(accion__icontains='carro') |
        Q(accion__icontains='consumo') |
        Q(accion__icontains='reposición') |
        Q(accion__icontains='precinto') |
        Q(accion__icontains='arsenal') |
        Q(accion__icontains='medicamento') |
        Q(accion__icontains='insumo') |
        Q(accion__icontains='paciente') |
        Q(accion__icontains='ges')
    )
    return qs.filter(operativo_q)


def _construir_actividad_supervision(limite=6, rol_usuario=Usuario.Rol.ADMINISTRADOR):
    """
    Construye el resumen de actividad reciente del Dashboard según rol:
    - Administrador: combina operaciones recientes y bloqueos 403 deduplicados.
    - Químico Farmacéutico: únicamente actividad operativa farmacéutica y clínica.
    """
    base_qs = _filtrar_auditoria_para_rol(AuditoriaInmutable.objects.all(), rol_usuario)
    recientes = list(
        base_qs.exclude(
            Q(accion__icontains='Cambio Rápido de Rol') |
            Q(accion__startswith='POST ') |
            Q(accion__startswith='PUT ') |
            Q(accion__startswith='PATCH ') |
            Q(accion__startswith='DELETE ')
        ).order_by('-timestamp')[:100]
    )

    operaciones = []
    operaciones_keys = set()
    logins = []
    bloqueos = []
    bloqueos_por_key = {}

    for aud in recientes:
        categoria, badge_label = _clasificar_evento_auditoria(aud.accion)
        clave = (aud.usuario_username, aud.accion, aud.entidad_afectada)

        if categoria == 'bloqueo':
            if clave in bloqueos_por_key:
                bloqueos_por_key[clave]['repeticiones'] += 1
            elif len(bloqueos) < 2:
                entrada = {
                    'aud': aud,
                    'categoria': categoria,
                    'badge_label': badge_label,
                    'repeticiones': 1,
                }
                bloqueos_por_key[clave] = entrada
                bloqueos.append(entrada)
        else:
            if clave in operaciones_keys:
                continue
            operaciones_keys.add(clave)
            entrada = {
                'aud': aud,
                'categoria': categoria,
                'badge_label': badge_label,
                'repeticiones': 1,
            }
            if 'inicio de sesión' in (aud.accion or '').lower():
                logins.append(entrada)
            else:
                operaciones.append(entrada)

    cupo_exitosas = limite - len(bloqueos)
    seleccionadas = operaciones[:cupo_exitosas]
    if len(seleccionadas) < cupo_exitosas:
        faltan = cupo_exitosas - len(seleccionadas)
        seleccionadas.extend(logins[:faltan])

    combinadas = seleccionadas + bloqueos
    combinadas.sort(key=lambda item: item['aud'].timestamp, reverse=True)
    return combinadas[:limite]


@login_required
def dashboard(request):
    """Dashboard principal con KPIs en tiempo real."""
    hoy = timezone.localdate()
    hace_30 = hoy + timedelta(days=30)
    hace_60 = hoy + timedelta(days=60)
    hace_90 = hoy + timedelta(days=90)
    hace_7_dias = hoy - timedelta(days=7)

    # KPIs principales
    total_medicamentos = Medicamento.objects.filter(activo=True).count()
    medicamentos_en_quiebre = sum(
        1 for m in Medicamento.objects.filter(activo=True).prefetch_related('lotes__ubicacion') if m.en_quiebre
    )

    lotes_vencidos = Lote.objects.filter(
        activo=True, en_cuarentena=False, fecha_vencimiento__lte=hoy
    ).count()
    lotes_por_vencer_30 = Lote.objects.filter(
        activo=True, en_cuarentena=False, fecha_vencimiento__gt=hoy, fecha_vencimiento__lte=hace_30
    ).count()
    lotes_por_vencer_60 = Lote.objects.filter(
        activo=True, en_cuarentena=False, fecha_vencimiento__gt=hace_30, fecha_vencimiento__lte=hace_60
    ).count()
    lotes_por_vencer_90 = Lote.objects.filter(
        activo=True, en_cuarentena=False, fecha_vencimiento__gt=hace_60, fecha_vencimiento__lte=hace_90
    ).count()

    escenario_activo, filtrar_escenario, _ = obtener_filtro_escenario(request)

    recetas_qs = Receta.objects.all()
    dispensaciones_qs = Dispensacion.objects.all()
    pacientes_qs = Paciente.objects.filter(activo=True)
    if filtrar_escenario and escenario_activo is not None:
        recetas_ids_esc = escenario_activo.recetas.values_list('id', flat=True)
        pacientes_ids_esc = escenario_activo.pacientes.values_list('id', flat=True)
        recetas_qs = recetas_qs.filter(id__in=recetas_ids_esc)
        dispensaciones_qs = dispensaciones_qs.filter(receta_id__in=recetas_ids_esc)
        pacientes_qs = pacientes_qs.filter(id__in=pacientes_ids_esc)

    recetas_hoy = recetas_qs.filter(fecha_emision=hoy).count()
    dispensaciones_hoy = dispensaciones_qs.filter(fecha__date=hoy).count()
    dispensaciones_semana = dispensaciones_qs.filter(fecha__date__gte=hace_7_dias).count()

    total_pacientes = pacientes_qs.count()

    # Datos para gráfico de dispensaciones últimos 7 días
    grafico_labels = []
    grafico_valores = []
    for i in range(6, -1, -1):
        dia = hoy - timedelta(days=i)
        grafico_labels.append(dia.strftime('%d/%m'))
        grafico_valores.append(
            dispensaciones_qs.filter(fecha__date=dia).count()
        )

    # Datos para gráfico de stock por categoría
    from farmacia.models import CategoriaMedicamento
    categorias = CategoriaMedicamento.objects.all()
    cat_labels = [c.nombre for c in categorias]
    cat_valores = [
        sum(m.stock_total for m in c.medicamentos.filter(activo=True))
        for c in categorias
    ]

    # Alertas y auditoría recientes desde PostgreSQL (JSONB), filtradas según rol
    if request.user.rol == Usuario.Rol.PERSONAL_CLINICO:
        alertas_recientes = AlertaSistema.objects.filter(tipo='carro_clinico')[:10]
    else:
        alertas_recientes = AlertaSistema.objects.all()[:10]
    auditoria_reciente = (
        _construir_actividad_supervision(limite=6, rol_usuario=request.user.rol)
        if request.user.rol in (Usuario.Rol.ADMINISTRADOR, Usuario.Rol.QUIMICO_FARMACEUTICO)
        else []
    )
    lotes_criticos_fefo = Lote.objects.filter(
        activo=True, en_cuarentena=False, cantidad_actual__gt=0, fecha_vencimiento__gt=hoy
    ).select_related('medicamento', 'ubicacion').order_by('fecha_vencimiento')[:6]
    from carros_clinicos.models import ConsumoCarroClinico
    carros_clinicos = CarroClinico.objects.filter(activo=True).prefetch_related('plantilla_items__medicamento')
    total_carros = carros_clinicos.count()
    carros_operativos = sum(
        1 for c in carros_clinicos if c.estado_efectivo == 'completo' and c.esta_completo
    )
    carros_en_reposicion = sum(
        1 for c in carros_clinicos if c.estado_efectivo == 'incompleto'
    )
    items_faltantes_carros = sum(
        1 for c in carros_clinicos for it in c.plantilla_items.all() if not it.esta_completo
    )
    mis_consumos_recientes = ConsumoCarroClinico.objects.filter(
        personal_clinico=request.user
    ).select_related('carro', 'item__medicamento').order_by('-fecha')[:8]

    context = {
        'total_medicamentos': total_medicamentos,
        'medicamentos_en_quiebre': medicamentos_en_quiebre,
        'lotes_vencidos': lotes_vencidos,
        'lotes_por_vencer_30': lotes_por_vencer_30,
        'lotes_por_vencer_60': lotes_por_vencer_60,
        'lotes_por_vencer_90': lotes_por_vencer_90,
        'recetas_hoy': recetas_hoy,
        'dispensaciones_hoy': dispensaciones_hoy,
        'dispensaciones_semana': dispensaciones_semana,
        'total_pacientes': total_pacientes,
        'grafico_labels': grafico_labels,
        'grafico_valores': grafico_valores,
        'cat_labels': cat_labels,
        'cat_valores': cat_valores,
        'alertas_recientes': alertas_recientes,
        'auditoria_reciente': auditoria_reciente,
        'lotes_criticos_fefo': lotes_criticos_fefo,
        'carros_clinicos': carros_clinicos,
        'total_carros': total_carros,
        'carros_operativos': carros_operativos,
        'carros_en_reposicion': carros_en_reposicion,
        'items_faltantes_carros': items_faltantes_carros,
        'mis_consumos_recientes': mis_consumos_recientes,
    }
    return render(request, 'core/dashboard.html', context)


@rol_requerido(
    'admin', 'quimico', 'tecnico',
    motivo='El Personal Clínico no está autorizado para consultar ni gestionar el padrón de pacientes.'
)
def paciente_list(request):
    """Lista de pacientes con búsqueda, filtro de inactivos (Admin/Q.F.) y programa GES activo."""
    from django.db.models import Prefetch
    from ges.models import InscripcionGES
    query = request.GET.get('q', '').strip()
    estado = request.GET.get('estado', '').strip()
    puede_ver_inactivos = request.user.rol in ('admin', 'quimico')
    mostrar_inactivos = puede_ver_inactivos and estado == 'todos'
    escenario_activo = EscenarioSimulacion.obtener_activo()

    base_qs = Paciente.objects.all() if mostrar_inactivos else Paciente.objects.filter(activo=True)
    pacientes = base_qs.prefetch_related(
        Prefetch(
            'inscripciones_ges',
            queryset=InscripcionGES.objects.filter(activa=True).select_related('patologia'),
            to_attr='programas_ges_activos'
        ),
    ).order_by('-activo', 'apellido_paterno', 'apellido_materno', 'nombres')
    escenario_sin_pacientes = False
    if escenario_activo is not None:
        pacientes = pacientes.filter(
            id__in=escenario_activo.pacientes.values_list('id', flat=True)
        )
        escenario_sin_pacientes = not escenario_activo.pacientes.filter(activo=True).exists()

    if query:
        pacientes = pacientes.filter(
            Q(rut__icontains=query) |
            Q(nombres__icontains=query) |
            Q(apellido_paterno__icontains=query) |
            Q(apellido_materno__icontains=query)
        )
    return render(request, 'core/paciente_list.html', {
        'pacientes': pacientes,
        'query': query,
        'estado': estado,
        'mostrar_inactivos': mostrar_inactivos,
        'escenario_sin_pacientes': escenario_sin_pacientes,
    })


@rol_requerido(
    'admin', 'quimico',
    motivo='Solo el Administrador (Docente) o el Químico Farmacéutico pueden crear pacientes en el padrón.'
)
def paciente_crear(request):
    """Crear un nuevo paciente (Escenarios de simulación por Admin o registro en Farmacia)."""
    previsiones = Paciente.Prevision.choices
    previsiones_validas = {codigo for codigo, _ in previsiones}

    if request.method == 'POST':
        rut = request.POST.get('rut', '').strip()
        nombres = request.POST.get('nombres', '').strip()
        apellido_paterno = request.POST.get('apellido_paterno', '').strip()
        apellido_materno = request.POST.get('apellido_materno', '').strip()
        fecha_nacimiento = request.POST.get('fecha_nacimiento', '').strip()
        sexo = request.POST.get('sexo', 'M').strip()
        prevision = request.POST.get('prevision', 'fonasa_a').strip()

        tercero_nombre = request.POST.get('tercero_autorizado_nombre', '').strip()
        tercero_rut_raw = request.POST.get('tercero_autorizado_rut', '').strip()
        tercero_parentesco = request.POST.get('tercero_autorizado_parentesco', '').strip()

        def _render_error(msg):
            messages.error(request, msg)
            return render(request, 'core/paciente_form.html', {
                'datos': request.POST,
                'previsiones': previsiones,
            })

        if not all([rut, nombres, apellido_paterno, apellido_materno, fecha_nacimiento, sexo, prevision]):
            return _render_error('Completa todos los campos obligatorios marcados con asterisco (*).')

        if not validar_rut(rut):
            return _render_error('El RUT ingresado no es válido. Verifica el formato y dígito verificador (Ej: 12.345.678-9).')

        rut_formateado = formatear_rut(rut)
        if Paciente.objects.filter(rut=rut_formateado).exists():
            return _render_error(f'Ya existe un paciente registrado con el RUT {rut_formateado}.')

        if prevision not in previsiones_validas:
            return _render_error('La previsión seleccionada no corresponde a la red pública habilitada (FONASA A-D, PRAIS o Sin Previsión).')

        if sexo not in ('M', 'F', 'I'):
            return _render_error('El sexo seleccionado no es válido.')

        try:
            fecha_nac_val = date.fromisoformat(fecha_nacimiento)
        except ValueError:
            return _render_error('La fecha de nacimiento ingresada no tiene un formato válido.')
        if fecha_nac_val > timezone.localdate():
            return _render_error('La fecha de nacimiento no puede ser futura.')

        tercero_rut_fmt = ''
        if tercero_rut_raw:
            if not validar_rut(tercero_rut_raw):
                return _render_error('El RUT del tercero autorizado no es válido. Verifica el formato y dígito verificador.')
            tercero_rut_fmt = formatear_rut(tercero_rut_raw)

        try:
            paciente = Paciente.objects.create(
                rut=rut_formateado,
                nombres=nombres,
                apellido_paterno=apellido_paterno,
                apellido_materno=apellido_materno,
                fecha_nacimiento=fecha_nac_val,
                sexo=sexo,
                direccion=request.POST.get('direccion', '').strip(),
                telefono=request.POST.get('telefono', '').strip(),
                email=request.POST.get('email', '').strip(),
                prevision=prevision,
                cronico=request.POST.get('cronico') == 'on',
                tercero_autorizado_nombre=tercero_nombre,
                tercero_autorizado_rut=tercero_rut_fmt,
                tercero_autorizado_parentesco=tercero_parentesco,
            )
            rol_ef = obtener_rol_efectivo(request)
            escenario_activo = EscenarioSimulacion.obtener_activo()
            incluir_en_activo = request.POST.get('incluir_en_escenario_activo') == 'on'
            if escenario_activo is not None and (rol_ef == 'quimico' or (rol_ef == 'admin' and incluir_en_activo)):
                escenario_activo.pacientes.add(paciente)
                escenario_activo.marcar_actualizado()

            registrar_auditoria(
                request.user,
                'Creación de Ficha de Paciente',
                f'Paciente {paciente.rut} ({paciente.nombre_completo})',
                valores_nuevos={
                    'rut': paciente.rut,
                    'prevision': paciente.prevision,
                    'cronico': paciente.cronico,
                    'tercero_autorizado': paciente.tercero_autorizado_nombre or None,
                }
            )
            messages.success(request, f'Paciente {paciente.nombre_completo} creado exitosamente.')
            return redirect('core:paciente_detalle', pk=paciente.pk)
        except Exception:
            logger.exception('Error inesperado al crear paciente')
            return _render_error('No fue posible registrar el paciente. Verifique los datos ingresados e intente nuevamente.')

    return render(request, 'core/paciente_form.html', {
        'previsiones': previsiones,
    })


@rol_requerido(
    'admin', 'quimico', 'tecnico',
    motivo='El Personal Clínico no está autorizado para acceder a fichas de pacientes ni historial de recetas.'
)
def paciente_detalle(request, pk):
    """Detalle de un paciente con CRUD completo según RBAC, gestión GES e historial de recetas."""
    from django.db.models import Exists, OuterRef
    from ges.models import PatologiaGES, InscripcionGES, CuotaGES
    from controlados.models import LibroControlados

    paciente = get_object_or_404(Paciente, pk=pk)
    sexos_choices = Paciente._meta.get_field('sexo').choices
    sexos_validos = {codigo for codigo, _ in sexos_choices}

    if request.method == 'POST':
        if request.user.rol not in ('admin', 'quimico'):
            return denegar_acceso(
                request,
                motivo='Solo el Administrador o el Químico Farmacéutico pueden editar fichas de pacientes o gestionar garantías GES.',
                roles_autorizados=('admin', 'quimico')
            )
        accion = (request.POST.get('accion') or '').strip()

        if accion == 'editar_paciente':
            previsiones_validas = {codigo for codigo, _ in Paciente.Prevision.choices}
            prevision_nueva = (request.POST.get('prevision') or paciente.prevision).strip()
            sexo_nuevo = (request.POST.get('sexo') or paciente.sexo).strip()
            fecha_nac_raw = (request.POST.get('fecha_nacimiento') or '').strip()
            nombres_n = (request.POST.get('nombres') or '').strip()
            ap_pat_n = (request.POST.get('apellido_paterno') or '').strip()
            ap_mat_n = (request.POST.get('apellido_materno') or '').strip()
            tercero_rut_raw = (request.POST.get('tercero_autorizado_rut') or '').strip()

            if not all([nombres_n, ap_pat_n, ap_mat_n]):
                messages.error(request, 'Nombres y apellidos son obligatorios.')
                return redirect('core:paciente_detalle', pk=paciente.pk)
            if tercero_rut_raw and not validar_rut(tercero_rut_raw):
                messages.error(request, 'El RUT del tercero autorizado no es válido.')
                return redirect('core:paciente_detalle', pk=paciente.pk)

            fecha_nac_val = paciente.fecha_nacimiento
            if fecha_nac_raw:
                try:
                    fecha_nac_val = date.fromisoformat(fecha_nac_raw)
                except ValueError:
                    messages.error(request, 'La fecha de nacimiento no tiene un formato válido (AAAA-MM-DD).')
                    return redirect('core:paciente_detalle', pk=paciente.pk)
                if fecha_nac_val > timezone.localdate():
                    messages.error(request, 'La fecha de nacimiento no puede ser futura.')
                    return redirect('core:paciente_detalle', pk=paciente.pk)

            anterior = {
                'nombre': paciente.nombre_completo,
                'prevision': paciente.prevision,
                'sexo': paciente.sexo,
                'cronico': paciente.cronico,
            }
            paciente.nombres = nombres_n
            paciente.apellido_paterno = ap_pat_n
            paciente.apellido_materno = ap_mat_n
            paciente.fecha_nacimiento = fecha_nac_val
            if sexo_nuevo in sexos_validos:
                paciente.sexo = sexo_nuevo
            paciente.telefono = (request.POST.get('telefono') or '').strip()
            paciente.email = (request.POST.get('email') or '').strip()
            paciente.direccion = (request.POST.get('direccion') or '').strip()
            if prevision_nueva in previsiones_validas:
                paciente.prevision = prevision_nueva
            paciente.cronico = request.POST.get('cronico') == 'on'
            paciente.tercero_autorizado_nombre = (request.POST.get('tercero_autorizado_nombre') or '').strip()
            paciente.tercero_autorizado_rut = formatear_rut(tercero_rut_raw) if tercero_rut_raw else ''
            paciente.tercero_autorizado_parentesco = (request.POST.get('tercero_autorizado_parentesco') or '').strip()
            paciente.save()
            registrar_auditoria(
                request.user,
                'Actualización de Ficha Clínica de Paciente',
                f'Paciente {paciente.rut}',
                valores_anteriores=anterior,
                valores_nuevos={
                    'nombre': paciente.nombre_completo,
                    'prevision': paciente.prevision,
                    'sexo': paciente.sexo,
                    'cronico': paciente.cronico,
                }
            )
            messages.success(request, 'Ficha del paciente actualizada correctamente.')
            return redirect('core:paciente_detalle', pk=paciente.pk)

        elif accion == 'inscribir_ges':
            hoy = date.today()
            pat_id_raw = (request.POST.get('patologia_id') or '').strip()
            if not pat_id_raw.isdigit():
                messages.error(request, 'Debe seleccionar una patología GES válida.')
                return redirect('core:paciente_detalle', pk=paciente.pk)
            pat = get_object_or_404(PatologiaGES, pk=int(pat_id_raw), activa=True)
            fecha_ini_raw = (request.POST.get('fecha_inicio_periodo') or '').strip()
            fecha_fin_raw = (request.POST.get('fecha_fin_periodo') or '').strip()
            try:
                fecha_ini = date.fromisoformat(fecha_ini_raw) if fecha_ini_raw else hoy
                fecha_fin = date.fromisoformat(fecha_fin_raw) if fecha_fin_raw else (fecha_ini + timedelta(days=365))
            except ValueError:
                messages.error(request, 'Las fechas del período GES no tienen un formato válido.')
                return redirect('core:paciente_detalle', pk=paciente.pk)
            if fecha_fin < fecha_ini:
                messages.error(request, 'La fecha de término del período GES no puede ser anterior al inicio.')
                return redirect('core:paciente_detalle', pk=paciente.pk)

            insc, created = InscripcionGES.objects.get_or_create(
                paciente=paciente,
                patologia=pat,
                defaults={
                    'fecha_inscripcion': hoy,
                    'fecha_inicio_periodo': fecha_ini,
                    'fecha_fin_periodo': fecha_fin,
                    'activa': True,
                }
            )
            if not created:
                insc.activa = True
                insc.fecha_inicio_periodo = fecha_ini
                insc.fecha_fin_periodo = fecha_fin
                insc.save()
            registrar_auditoria(
                request.user,
                'Acreditación de Paciente en Patología GES/AUGE',
                f'{paciente.rut} - {pat.nombre}',
                valores_nuevos={'patologia': pat.codigo, 'paciente': paciente.nombre_completo}
            )
            messages.success(request, f'Paciente acreditado en {pat.nombre} (GES/AUGE).')
            return redirect('core:paciente_detalle', pk=paciente.pk)

        elif accion == 'gestionar_ges':
            insc_id_raw = (request.POST.get('inscripcion_id') or '').strip()
            subaccion = (request.POST.get('subaccion') or '').strip()
            if not insc_id_raw.isdigit():
                messages.error(request, 'Inscripción GES no válida.')
                return redirect('core:paciente_detalle', pk=paciente.pk)
            insc = get_object_or_404(
                InscripcionGES.objects.select_related('patologia'),
                pk=int(insc_id_raw),
                paciente=paciente,
            )
            hoy = date.today()
            if subaccion == 'toggle_estado':
                insc.activa = not insc.activa
                insc.save(update_fields=['activa'])
                estado_txt = 'reactivada' if insc.activa else 'suspendida'
                registrar_auditoria(
                    request.user,
                    'Actualización de Estado GES/AUGE',
                    f'{paciente.rut} - {insc.patologia.codigo}',
                    valores_nuevos={'activa': insc.activa},
                )
                messages.success(request, f'Garantía [{insc.patologia.codigo}] {estado_txt}.')
            elif subaccion == 'renovar':
                insc.fecha_inicio_periodo = hoy
                insc.fecha_fin_periodo = hoy + timedelta(days=365)
                insc.activa = True
                insc.save(update_fields=['fecha_inicio_periodo', 'fecha_fin_periodo', 'activa'])
                registrar_auditoria(
                    request.user,
                    'Renovación de Período GES/AUGE',
                    f'{paciente.rut} - {insc.patologia.codigo}',
                    valores_nuevos={'fecha_fin_periodo': insc.fecha_fin_periodo.strftime('%d/%m/%Y')},
                )
                messages.success(request, f'Período GES [{insc.patologia.codigo}] renovado por 1 año.')
            elif subaccion == 'eliminar':
                if CuotaGES.objects.filter(inscripcion=insc).exists():
                    messages.error(
                        request,
                        f'No se puede quitar [{insc.patologia.codigo}] porque ya tiene cuotas entregadas. Suspéndala en su lugar.'
                    )
                else:
                    cod = insc.patologia.codigo
                    nom = insc.patologia.nombre
                    insc.delete()
                    registrar_auditoria(
                        request.user,
                        'Eliminación de Inscripción GES sin Cuotas',
                        f'{paciente.rut} - {cod} ({nom})',
                        valores_anteriores={'patologia': cod},
                    )
                    messages.success(request, f'Inscripción GES [{cod}] eliminada de la ficha.')
            return redirect('core:paciente_detalle', pk=paciente.pk)

        elif accion == 'toggle_activo_paciente':
            paciente.activo = not paciente.activo
            paciente.save(update_fields=['activo'])
            esc_act = EscenarioSimulacion.obtener_activo()
            if esc_act and esc_act.pacientes.filter(pk=paciente.pk).exists():
                esc_act.marcar_actualizado()
            accion_txt = 'Reactivación de Ficha de Paciente' if paciente.activo else 'Egreso / Desactivación de Ficha de Paciente'
            registrar_auditoria(
                request.user,
                accion_txt,
                f'Paciente {paciente.rut} ({paciente.nombre_completo})',
                valores_nuevos={'activo': paciente.activo},
            )
            if paciente.activo:
                messages.success(request, f'Ficha de {paciente.nombre_completo} reactivada en el padrón.')
            else:
                messages.warning(request, f'Ficha de {paciente.nombre_completo} desactivada (egreso del padrón, historial preservado).')
            return redirect('core:paciente_detalle', pk=paciente.pk)

        elif accion == 'eliminar_paciente':
            if request.user.rol != 'admin':
                return denegar_acceso(
                    request,
                    motivo='Solo el Administrador (Docente) puede eliminar físicamente una ficha sin historial clínico.',
                    roles_autorizados=('admin',)
                )
            tiene_hist = (
                paciente.recetas.exists()
                or paciente.inscripciones_ges.exists()
                or CuotaGES.objects.filter(inscripcion__paciente=paciente).exists()
                or LibroControlados.objects.filter(paciente=paciente).exists()
            )
            if tiene_hist:
                messages.error(
                    request,
                    'No se puede eliminar físicamente esta ficha porque posee recetas, inscripciones/cuotas GES o registros controlados (Ley 20.584). Use "Desactivar Ficha".'
                )
                return redirect('core:paciente_detalle', pk=paciente.pk)
            rut_del = paciente.rut
            nom_del = paciente.nombre_completo
            esc_act = EscenarioSimulacion.obtener_activo()
            estaba_en_act = esc_act is not None and esc_act.pacientes.filter(pk=paciente.pk).exists()
            try:
                paciente.delete()
            except ProtectedError:
                messages.error(
                    request,
                    'No se puede eliminar físicamente esta ficha porque tiene registros clínicos asociados. Use "Desactivar Ficha".'
                )
                return redirect('core:paciente_detalle', pk=paciente.pk)
            if estaba_en_act:
                esc_act.marcar_actualizado()
            registrar_auditoria(
                request.user,
                'Eliminación Física de Ficha de Paciente (Sin Historial)',
                f'Paciente {rut_del} ({nom_del})',
                valores_anteriores={'rut': rut_del, 'nombre': nom_del},
            )
            messages.success(request, f'Ficha de {nom_del} ({rut_del}) eliminada definitivamente.')
            return redirect('core:paciente_list')

    recetas = paciente.recetas.all()[:20]
    inscripciones_ges = (
        paciente.inscripciones_ges.select_related('patologia')
        .annotate(tiene_cuotas=Exists(CuotaGES.objects.filter(inscripcion=OuterRef('pk'))))
        .order_by('-activa', 'patologia__codigo')
    )
    patologias_ges = PatologiaGES.objects.filter(activa=True).order_by('codigo')
    tiene_historial_clinico = (
        paciente.recetas.exists()
        or paciente.inscripciones_ges.exists()
        or CuotaGES.objects.filter(inscripcion__paciente=paciente).exists()
        or LibroControlados.objects.filter(paciente=paciente).exists()
    )
    hoy = timezone.localdate()
    return render(request, 'core/paciente_detalle.html', {
        'paciente': paciente,
        'recetas': recetas,
        'inscripciones_ges': inscripciones_ges,
        'patologias_ges': patologias_ges,
        'previsiones': Paciente.Prevision.choices,
        'sexos': sexos_choices,
        'tiene_historial_clinico': tiene_historial_clinico,
        'hoy_iso': hoy.isoformat(),
        'fin_ges_iso': (hoy + timedelta(days=365)).isoformat(),
        'abrir_editar': request.GET.get('editar') == '1',
    })


@login_required
def api_validar_rut(request):
    """API endpoint para validar RUT vía AJAX (consulta duplicado solo a roles autorizados)."""
    rut = request.GET.get('rut', '')
    es_valido = validar_rut(rut)
    formateado = formatear_rut(rut) if es_valido else None
    duplicado = False
    if (
        es_valido
        and request.GET.get('check_paciente') == '1'
        and request.user.rol in ('admin', 'quimico', 'tecnico')
    ):
        duplicado = Paciente.objects.filter(rut=formateado).exists()
    return JsonResponse({
        'rut': rut,
        'valido': es_valido,
        'formateado': formateado,
        'duplicado': duplicado,
    })


_AUDITORIA_ETIQUETAS = {
    'cantidad': 'Cantidad',
    'cantidad_solicitada': 'Cantidad solicitada',
    'cantidad_traspasada': 'Cantidad traspasada',
    'saldo': 'Saldo en libro',
    'motivo': 'Motivo',
    'paciente': 'Paciente',
    'medico': 'Médico prescriptor',
    'tipo': 'Tipo',
    'prevision': 'Previsión',
    'cronico': 'Paciente crónico',
    'activo': 'Estado',
    'eliminado': 'Eliminado',
    'tercero_autorizado': 'Retiro por tercero',
    'rol': 'Rol',
    'rol_actual': 'Rol actual',
    'rol_nuevo': 'Nuevo rol',
    'roles_autorizados': 'Roles autorizados',
    'escenario_activo': 'Escenario activo',
    'incidencias_aplicadas': 'Incidencias cargadas',
    'ubicacion': 'Ubicación',
    'lote': 'Lote',
    'lote_sugerido_fefo': 'Lote sugerido (FEFO)',
    'estado': 'Estado',
    'estado_carro': 'Estado del carro',
    'estado_actual': 'Estado actual',
    'precinto': 'N° de precinto',
    'guia_despacho': 'Guía de despacho',
    'proveedor': 'Proveedor',
    'aprobador_qf': 'Aprobado por Q.F.',
    'visacion_qf': 'Visación Q.F.',
    'formato': 'Formato',
    'bytes': 'Tamaño del archivo',
    'ruta': 'Ruta consultada',
    'metodo': 'Operación HTTP',
    'username': 'Usuario',
    'rut': 'RUT',
    'nombre': 'Nombre',
    'patologia': 'Patología GES',
    'medicamento': 'Medicamento',
    'medicamento_eliminado': 'Medicamento retirado',
    'variacion': 'Variación de stock',
    'modo': 'Modalidad',
    'codigo': 'Código',
    'stock_minimo': 'Stock mínimo',
    'fecha_vencimiento': 'Fecha de vencimiento',
    'observaciones': 'Observaciones',
    'numero_orden': 'N° de orden',
    'items': 'Ítems registrados',
    'items_sugeridos': 'Ítems sugeridos',
    'lotes_ingresados': 'Lotes ingresados',
    'con_historial': 'Con historial previo',
    'folio_controlados': 'Folio Libro Controlados',
    'folios_controlados': 'Folios Libro Controlados',
    'receta': 'N° de receta',
    'quimico_responsable': 'Q.F. responsable',
    'origen': 'Origen del movimiento',
    'firma_registrada': 'Firma digital Q.F.',
    'password_actualizada': 'Contraseña actualizada',
    'pin_actualizado': 'PIN Controlados actualizado',
    'pin_personalizado': 'PIN Controlados personalizado',
    'cantidad_por_cuota': 'Unidades por cuota',
    'cuotas_autorizadas': 'Cuotas anuales autorizadas',
    'fecha_fin_periodo': 'Vigencia GES hasta',
}


def _pin_qf_por_defecto():
    """Retorna SEED_QF_PIN desde entorno o genera un PIN aleatorio de 6 dígitos (sin secretos quemados)."""
    return os.environ.get('SEED_QF_PIN', '').strip() or f'{secrets.randbelow(900000) + 100000}'

_AUDITORIA_VALORES = {
    'admin': 'Administrador',
    'quimico': 'Químico Farmacéutico',
    'tecnico': 'Técnico en Farmacia',
    'clinico': 'Personal Clínico',
    'retenida': 'Receta Retenida',
    'cheque': 'Receta Cheque',
    'simple': 'Receta Simple',
    'cronica': 'Receta Crónica',
    'fonasa_a': 'FONASA Tramo A',
    'fonasa_b': 'FONASA Tramo B',
    'fonasa_c': 'FONASA Tramo C',
    'fonasa_d': 'FONASA Tramo D',
    'prais': 'PRAIS',
    'pendiente': 'Pendiente',
    'enviada': 'Aprobada Q.F.',
    'recepcionada': 'Recepcionada en Bodega',
    'anulada': 'Anulada',
    'paro': 'Carro de Paro',
    'unidosis': 'Carro Unidosis',
    'procedimientos': 'Carro de Procedimientos / Curaciones',
    'cenabast': 'Remesa CENABAST',
    'urgencia': 'Pedido Urgente',
    'convenio': 'Adquisición Directa',
}


def _formatear_valor_auditoria(clave, valor):
    """Convierte un valor técnico de auditoría en texto legible para docentes."""
    if valor is None or valor == '':
        return 'No especificado'
    if isinstance(valor, bool):
        if clave == 'activo':
            return 'Activa' if valor else 'Inactiva'
        return 'Sí' if valor else 'No'
    if clave == 'bytes' and isinstance(valor, (int, float)):
        if valor >= 1024:
            return f'{valor / 1024:.1f} KB'
        return f'{int(valor)} bytes'
    if isinstance(valor, list):
        if not valor:
            return 'Ninguno'
        if clave == 'roles_autorizados':
            return ', '.join(_AUDITORIA_VALORES.get(str(v), str(v)) for v in valor)
        return valor
    if isinstance(valor, dict):
        return ', '.join(
            f"{_AUDITORIA_ETIQUETAS.get(k, k.replace('_', ' ').capitalize())}: {v}"
            for k, v in valor.items()
        )
    s = str(valor)
    return _AUDITORIA_VALORES.get(s, s)


def _formatear_detalle_auditoria(reg):
    """Construye una estructura amigable (cambios, datos y listas) sin mostrar JSON crudo."""
    prev = reg.valores_anteriores if isinstance(reg.valores_anteriores, dict) else {}
    curr = reg.valores_nuevos if isinstance(reg.valores_nuevos, dict) else {}

    cambios = []
    datos = []
    listas = []
    claves_procesadas = set()

    # 1. Claves presentes en ambos estados (Antes -> Después)
    for k in prev:
        if k in curr:
            claves_procesadas.add(k)
            etiqueta = _AUDITORIA_ETIQUETAS.get(k, k.replace('_', ' ').capitalize())
            v_ant = _formatear_valor_auditoria(k, prev[k])
            v_nue = _formatear_valor_auditoria(k, curr[k])
            if str(prev[k]) != str(curr[k]):
                cambios.append({'etiqueta': etiqueta, 'antes': v_ant, 'despues': v_nue})
            else:
                datos.append({'etiqueta': etiqueta, 'valor': f'{v_nue} (sin variación)'})

    # 2. Claves solo en valores_anteriores (registros retirados / estado previo)
    for k, v in prev.items():
        if k in claves_procesadas:
            continue
        etiqueta = _AUDITORIA_ETIQUETAS.get(k, k.replace('_', ' ').capitalize())
        val_fmt = _formatear_valor_auditoria(k, v)
        if isinstance(val_fmt, list):
            listas.append({'etiqueta': f'{etiqueta} (anterior)', 'items': val_fmt})
        else:
            datos.append({'etiqueta': f'{etiqueta} anterior', 'valor': val_fmt})

    # 3. Claves nuevas o informativas en valores_nuevos
    for k, v in curr.items():
        if k in claves_procesadas:
            continue
        etiqueta = _AUDITORIA_ETIQUETAS.get(k, k.replace('_', ' ').capitalize())
        val_fmt = _formatear_valor_auditoria(k, v)
        if isinstance(val_fmt, list):
            listas.append({'etiqueta': etiqueta, 'items': val_fmt})
        else:
            datos.append({'etiqueta': etiqueta, 'valor': val_fmt})

    return {
        'cambios': cambios,
        'datos': datos,
        'listas': listas,
        'tiene_contenido': bool(cambios or datos or listas),
    }


@rol_requerido(
    'admin', 'quimico',
    motivo='El padrón de Médicos Prescriptores solo puede ser consultado por el Administrador o el Químico Farmacéutico.'
)
def medico_list(request):
    """Padrón de Médicos Prescriptores (Admin: gestiona CRUD; Q.F.: solo consulta y verificación SIS)."""
    if request.method == 'POST':
        if request.user.rol != Usuario.Rol.ADMINISTRADOR:
            return denegar_acceso(
                request,
                motivo='Solo el Administrador (Docente) está autorizado para registrar o modificar Médicos Prescriptores.',
                roles_autorizados=('admin',)
            )
        accion = request.POST.get('accion', '').strip()
        try:
            if accion == 'crear':
                rut_raw = request.POST.get('rut', '').strip()
                nombres = request.POST.get('nombres', '').strip()
                ap_pat = request.POST.get('apellido_paterno', '').strip()
                ap_mat = request.POST.get('apellido_materno', '').strip()
                especialidad = request.POST.get('especialidad', '').strip()
                sis = request.POST.get('registro_sis', '').strip().upper()

                if not rut_raw or not nombres or not ap_pat or not sis:
                    raise ValueError('Complete RUT, nombres, apellido paterno y Registro SIS.')
                if not validar_rut(rut_raw):
                    raise ValueError('El RUT ingresado no es válido (verifique dígito verificador).')
                rut_fmt = formatear_rut(rut_raw)
                if MedicoPrescriptor.objects.filter(rut__iexact=rut_fmt).exists():
                    raise ValueError(f'Ya existe un médico registrado con RUT {rut_fmt}.')
                if MedicoPrescriptor.objects.filter(registro_sis__iexact=sis).exists():
                    raise ValueError(f'Ya existe un médico registrado con Registro SIS {sis}.')

                med = MedicoPrescriptor.objects.create(
                    rut=rut_fmt,
                    nombres=nombres,
                    apellido_paterno=ap_pat,
                    apellido_materno=ap_mat,
                    especialidad=especialidad,
                    registro_sis=sis,
                    habilitado=True,
                )
                registrar_auditoria(
                    request.user,
                    'Registro de Médico Prescriptor',
                    f'Dr(a). {med.nombre_completo} ({med.rut})',
                    valores_nuevos={'rut': med.rut, 'registro_sis': med.registro_sis, 'especialidad': med.especialidad or 'Medicina General'}
                )
                messages.success(request, f'Médico Dr(a). {med.nombre_completo} registrado correctamente.')

            elif accion == 'editar':
                med_raw = (request.POST.get('medico_id') or '').strip()
                if not med_raw.isdigit():
                    raise ValueError('Identificador de médico prescriptor inválido.')
                med = get_object_or_404(MedicoPrescriptor, pk=int(med_raw))
                rut_raw = request.POST.get('rut', '').strip()
                nombres = request.POST.get('nombres', '').strip()
                ap_pat = request.POST.get('apellido_paterno', '').strip()
                ap_mat = request.POST.get('apellido_materno', '').strip()
                especialidad = request.POST.get('especialidad', '').strip()
                sis = request.POST.get('registro_sis', '').strip().upper()
                habilitado = request.POST.get('habilitado') == '1'

                if not rut_raw or not nombres or not ap_pat or not sis:
                    raise ValueError('Complete RUT, nombres, apellido paterno y Registro SIS.')
                if not validar_rut(rut_raw):
                    raise ValueError('El RUT ingresado no es válido.')
                rut_fmt = formatear_rut(rut_raw)
                if MedicoPrescriptor.objects.filter(rut__iexact=rut_fmt).exclude(pk=med.pk).exists():
                    raise ValueError(f'Ya existe otro médico con RUT {rut_fmt}.')
                if MedicoPrescriptor.objects.filter(registro_sis__iexact=sis).exclude(pk=med.pk).exists():
                    raise ValueError(f'Ya existe otro médico con Registro SIS {sis}.')

                ant = {'registro_sis': med.registro_sis, 'especialidad': med.especialidad, 'habilitado': med.habilitado}
                med.rut = rut_fmt
                med.nombres = nombres
                med.apellido_paterno = ap_pat
                med.apellido_materno = ap_mat
                med.especialidad = especialidad
                med.registro_sis = sis
                med.habilitado = habilitado
                med.save()

                registrar_auditoria(
                    request.user,
                    'Actualización de Médico Prescriptor',
                    f'Dr(a). {med.nombre_completo} ({med.rut})',
                    valores_anteriores=ant,
                    valores_nuevos={'registro_sis': med.registro_sis, 'especialidad': med.especialidad, 'habilitado': med.habilitado}
                )
                messages.success(request, f'Datos de Dr(a). {med.nombre_completo} actualizados.')

            elif accion == 'toggle_habilitado':
                med_raw = (request.POST.get('medico_id') or '').strip()
                if not med_raw.isdigit():
                    raise ValueError('Identificador de médico prescriptor inválido.')
                med = get_object_or_404(MedicoPrescriptor, pk=int(med_raw))
                estado_ant = med.habilitado
                med.habilitado = not med.habilitado
                med.save(update_fields=['habilitado'])
                registrar_auditoria(
                    request.user,
                    'Cambio de habilitación de Médico Prescriptor',
                    f'Dr(a). {med.nombre_completo} ({med.rut})',
                    valores_anteriores={'habilitado': estado_ant},
                    valores_nuevos={'habilitado': med.habilitado}
                )
                etiqueta = 'habilitado' if med.habilitado else 'inhabilitado'
                messages.success(request, f'Dr(a). {med.nombre_completo} ha sido {etiqueta}.')
        except ValueError as ve:
            messages.error(request, str(ve))
        except Exception:
            logger.exception('Error inesperado al guardar médico prescriptor')
            messages.error(request, 'No fue posible guardar el médico prescriptor. Verifique los datos e intente nuevamente.')
        return redirect('core:medico_list')

    query = request.GET.get('q', '').strip()
    estado_filtro = request.GET.get('estado', '').strip()
    medicos = MedicoPrescriptor.objects.all()
    if query:
        medicos = medicos.filter(
            Q(rut__icontains=query)
            | Q(nombres__icontains=query)
            | Q(apellido_paterno__icontains=query)
            | Q(apellido_materno__icontains=query)
            | Q(especialidad__icontains=query)
            | Q(registro_sis__icontains=query)
        )
    if estado_filtro == 'habilitado':
        medicos = medicos.filter(habilitado=True)
    elif estado_filtro == 'inhabilitado':
        medicos = medicos.filter(habilitado=False)

    return render(request, 'core/medico_list.html', {
        'medicos': medicos,
        'query': query,
        'estado_filtro': estado_filtro,
    })


@require_POST
@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede registrar nuevos Médicos Prescriptores.'
)
def api_medico_crear(request):
    """Endpoint AJAX para crear un Médico Prescriptor en vivo sin salir del formulario de receta."""
    try:
        payload = json.loads(request.body.decode('utf-8')) if request.content_type == 'application/json' else request.POST
        rut_raw = str(payload.get('rut', '')).strip()
        nombres = str(payload.get('nombres', '')).strip()
        ap_pat = str(payload.get('apellido_paterno', '')).strip()
        ap_mat = str(payload.get('apellido_materno', '')).strip()
        especialidad = str(payload.get('especialidad', '')).strip()
        sis = str(payload.get('registro_sis', '')).strip().upper()

        if not rut_raw or not nombres or not ap_pat or not sis:
            return JsonResponse({'ok': False, 'error': 'Complete RUT, nombres, apellido paterno y Registro SIS.'}, status=400)
        if not validar_rut(rut_raw):
            return JsonResponse({'ok': False, 'error': 'El RUT ingresado no es válido.'}, status=400)
        rut_fmt = formatear_rut(rut_raw)
        if MedicoPrescriptor.objects.filter(rut__iexact=rut_fmt).exists():
            return JsonResponse({'ok': False, 'error': f'Ya existe un médico con RUT {rut_fmt}.'}, status=400)
        if MedicoPrescriptor.objects.filter(registro_sis__iexact=sis).exists():
            return JsonResponse({'ok': False, 'error': f'Ya existe un médico con Registro SIS {sis}.'}, status=400)

        med = MedicoPrescriptor.objects.create(
            rut=rut_fmt,
            nombres=nombres,
            apellido_paterno=ap_pat,
            apellido_materno=ap_mat,
            especialidad=especialidad,
            registro_sis=sis,
            habilitado=True,
        )
        registrar_auditoria(
            request.user,
            'Registro de Médico Prescriptor',
            f'Dr(a). {med.nombre_completo} ({med.rut})',
            valores_nuevos={'rut': med.rut, 'registro_sis': med.registro_sis, 'especialidad': med.especialidad or 'Medicina General'}
        )
        return JsonResponse({
            'ok': True,
            'medico': {
                'id': med.pk,
                'text': str(med),
                'rut': med.rut,
                'registro_sis': med.registro_sis,
            }
        })
    except Exception:
        logger.exception('Error inesperado en api_medico_crear')
        return JsonResponse({'ok': False, 'error': 'No fue posible registrar el médico prescriptor. Verifique los datos ingresados.'}, status=400)


@rol_requerido(
    'admin', 'quimico',
    motivo='La bitácora de auditoría inmutable solo puede ser consultada por el Administrador o el Químico Farmacéutico.'
)
def auditoria_list(request):
    """Visor de la Bitácora de Auditoría (Admin: total; Q.F.: solo operativa farmacéutica/clínica)."""
    rol_filtro = request.GET.get('rol', '').strip()
    q = request.GET.get('q', '').strip()
    fecha_filtro = request.GET.get('fecha', '').strip()
    registros = (
        _filtrar_auditoria_para_rol(AuditoriaInmutable.objects.all(), request.user.rol)
        .exclude(accion__startswith='POST /')
        .exclude(accion__startswith='GET /')
        .exclude(accion__startswith='PUT /')
        .exclude(accion__startswith='PATCH /')
        .exclude(accion__startswith='DELETE /')
    )
    if request.user.rol == Usuario.Rol.ADMINISTRADOR:
        roles_filtro = Usuario.Rol.choices
    else:
        roles_filtro = [
            (val, label) for val, label in Usuario.Rol.choices
            if val != Usuario.Rol.ADMINISTRADOR
        ]
        if rol_filtro == Usuario.Rol.ADMINISTRADOR:
            rol_filtro = ''
    if rol_filtro:
        registros = registros.filter(rol=rol_filtro)
    if q:
        registros = registros.filter(
            Q(accion__icontains=q) |
            Q(entidad_afectada__icontains=q) |
            Q(usuario_username__icontains=q)
        )
    if fecha_filtro:
        try:
            fecha_obj = date.fromisoformat(fecha_filtro)
            registros = registros.filter(timestamp__date=fecha_obj)
        except ValueError:
            fecha_filtro = ''
    registros_lista = list(registros[:100])
    for reg in registros_lista:
        reg.detalle_legible = _formatear_detalle_auditoria(reg)
    return render(request, 'core/auditoria_list.html', {
        'registros': registros_lista,
        'rol_filtro': rol_filtro,
        'q': q,
        'fecha_filtro': fecha_filtro,
        'roles': roles_filtro,
    })


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para descargar respaldos de la base de datos.'
)
def descargar_respaldo_bd(request):
    """Genera y descarga un respaldo JSON completo de los modelos operativos del CESFAM (RNF)."""
    buf = io.StringIO()
    call_command(
        'dumpdata',
        'core', 'farmacia', 'dispensacion', 'ges', 'controlados', 'carros_clinicos',
        exclude=['core.Usuario'],
        indent=2,
        stdout=buf,
    )
    contenido = buf.getvalue()
    nombre_archivo = f"cesfam_respaldo_bd_{timezone.localtime(timezone.now()).strftime('%Y%m%d_%H%M%S')}.json"
    registrar_auditoria(
        request.user,
        'Descarga de Respaldo de Base de Datos (JSON)',
        nombre_archivo,
        valores_nuevos={'formato': 'JSON dumpdata', 'bytes': len(contenido.encode('utf-8'))}
    )
    response = HttpResponse(contenido, content_type='application/json; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}"'
    response['Cache-Control'] = 'no-store'
    return response


IMPORT_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
IMPORT_MAX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024  # 20 MB anti zip-bomb
IMPORT_MAX_FILAS = 500
IMPORT_COLUMNAS_REQUERIDAS = ('rut', 'nombres', 'apellidos', 'correo', 'telefono', 'seccion', 'rol')

IMPORT_EXTENSIONES_PELIGROSAS = {
    '.exe', '.dll', '.bat', '.cmd', '.com', '.msi', '.ps1', '.vbs', '.js',
    '.jse', '.sh', '.php', '.py', '.rb', '.pl', '.html', '.htm', '.svg',
    '.xml', '.jar', '.scr', '.pif', '.xlsm', '.xlsb', '.docm',
}

IMPORT_FIRMAS_PROHIBIDAS_CSV = (
    b'MZ',
    b'\x7fELF',
    b'PK\x03\x04',
    b'PK\x05\x06',
    b'%PDF',
    b'\x89PNG',
    b'\xff\xd8\xff',
    b'GIF8',
    b'#!/',
    b'<?php',
    b'<!doctype html',
    b'<html',
    b'<script',
)

IMPORT_ROLES_ALIAS = {
    'admin': Usuario.Rol.ADMINISTRADOR,
    'administrador': Usuario.Rol.ADMINISTRADOR,
    'administrador (docente)': Usuario.Rol.ADMINISTRADOR,
    'docente': Usuario.Rol.ADMINISTRADOR,
    'quimico': Usuario.Rol.QUIMICO_FARMACEUTICO,
    'quimico farmaceutico': Usuario.Rol.QUIMICO_FARMACEUTICO,
    'qf': Usuario.Rol.QUIMICO_FARMACEUTICO,
    'q.f.': Usuario.Rol.QUIMICO_FARMACEUTICO,
    'q.f': Usuario.Rol.QUIMICO_FARMACEUTICO,
    'tecnico': Usuario.Rol.TECNICO_FARMACIA,
    'tecnico en farmacia': Usuario.Rol.TECNICO_FARMACIA,
    'tecnico farmacia': Usuario.Rol.TECNICO_FARMACIA,
    'tens': Usuario.Rol.TECNICO_FARMACIA,
    'clinico': Usuario.Rol.PERSONAL_CLINICO,
    'personal clinico': Usuario.Rol.PERSONAL_CLINICO,
    'enfermero': Usuario.Rol.PERSONAL_CLINICO,
    'enfermera': Usuario.Rol.PERSONAL_CLINICO,
    'medico': Usuario.Rol.PERSONAL_CLINICO,
    'matrona': Usuario.Rol.PERSONAL_CLINICO,
}


def _normalizar_texto_ascii(valor):
    texto = unicodedata.normalize('NFKD', str(valor or '').strip())
    return ''.join(ch for ch in texto if not unicodedata.combining(ch))


def _normalizar_encabezado(valor):
    limpio = _normalizar_texto_ascii(valor).lower()
    limpio = re.sub(r'[^a-z0-9]+', '_', limpio).strip('_')
    return limpio


def _generar_username_disponible(nombres, apellidos, rut_limpio, existentes):
    n_clean = re.sub(r'[^a-z0-9]+', '', _normalizar_texto_ascii(nombres).lower())
    a_tokens = [
        re.sub(r'[^a-z0-9]+', '', t)
        for t in _normalizar_texto_ascii(apellidos).lower().split()
        if t.strip()
    ]
    a_clean = a_tokens[0] if a_tokens else ''
    if n_clean and a_clean:
        base = f'{n_clean[0]}.{a_clean}'[:24]
    elif a_clean:
        base = a_clean[:24]
    else:
        base = f'est_{rut_limpio.lower()}'[:24]

    candidato = base
    sufijo = 2
    while candidato in existentes:
        candidato = f'{base[:20]}{sufijo}'
        sufijo += 1
    existentes.add(candidato)
    return candidato


def _tiene_inyeccion_formula(valor, permitir_mas=False):
    if not valor:
        return False
    primer = valor[0]
    if primer in ('=', '@', '\t', '\r'):
        return True
    if primer == '-':
        return True
    if primer == '+' and not permitir_mas:
        return True
    return False


def _extraer_filas_archivo_curso(archivo):
    """
    Valida estrictamente extensión, tamaño y contenido real de un archivo .csv o .xlsx
    y devuelve (filas_como_listas_de_str, error_str_o_None).
    """
    nombre = os.path.basename(getattr(archivo, 'name', '') or '').strip()
    if not nombre or '/' in nombre or '\\' in nombre:
        return None, 'Nombre de archivo inválido.'

    nombre_lower = nombre.lower()
    _, ext = os.path.splitext(nombre_lower)
    if ext not in ('.csv', '.xlsx'):
        return None, f'Extensión no permitida ({ext or "sin extensión"}). Solo se aceptan archivos .csv o .xlsx.'

    # Rechazar dobles extensiones sospechosas (ej. payload.exe.csv, shell.php.xlsx)
    partes_nombre = nombre_lower.split('.')
    if len(partes_nombre) > 2:
        for parte in partes_nombre[1:-1]:
            if f'.{parte}' in IMPORT_EXTENSIONES_PELIGROSAS:
                return None, 'Archivo rechazado por doble extensión potencialmente peligrosa.'

    if archivo.size is None or archivo.size == 0:
        return None, 'El archivo está vacío.'
    if archivo.size > IMPORT_MAX_BYTES:
        return None, 'El archivo supera el tamaño máximo permitido de 2 MB.'

    raw_bytes = archivo.read(IMPORT_MAX_BYTES + 1)
    if not raw_bytes:
        return None, 'El archivo no contiene datos.'
    if len(raw_bytes) > IMPORT_MAX_BYTES:
        return None, 'El archivo supera el tamaño máximo permitido de 2 MB.'

    if ext == '.xlsx':
        if not raw_bytes.startswith(b'PK\x03\x04'):
            return None, 'El archivo .xlsx no corresponde a un libro Excel válido (firma binaria inválida o archivo renombrado).'
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes), 'r') as zf:
                nombres_zip = zf.namelist()
                if '[Content_Types].xml' not in nombres_zip or 'xl/workbook.xml' not in nombres_zip:
                    return None, 'El archivo .xlsx no contiene una estructura válida de libro Excel.'
                total_descomprimido = 0
                for info in zf.infolist():
                    miembro = info.filename.replace('\\', '/')
                    if '..' in miembro.split('/'):
                        return None, 'El archivo .xlsx contiene rutas internas no permitidas.'
                    miembro_lower = miembro.lower()
                    if 'vbaproject.bin' in miembro_lower or miembro_lower.endswith(('.exe', '.dll', '.js', '.vbs', '.ps1', '.sh', '.bat')):
                        return None, 'Archivo .xlsx rechazado: no se permiten macros ni binarios incrustados.'
                    total_descomprimido += info.file_size
                    if total_descomprimido > IMPORT_MAX_UNCOMPRESSED_BYTES:
                        return None, 'Archivo .xlsx rechazado: supera el límite seguro de descompresión.'
                    if miembro_lower.endswith(('.xml', '.rels')):
                        contenido_xml = zf.read(info.filename).upper()
                        if b'<!DOCTYPE' in contenido_xml or b'<!ENTITY' in contenido_xml:
                            return None, 'Archivo .xlsx rechazado: contiene declaraciones XML externas no permitidas.'
        except zipfile.BadZipFile:
            return None, 'El archivo .xlsx está dañado o no es un archivo Excel real.'

        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
            try:
                ws = wb.active
                filas = []
                for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                    if idx > IMPORT_MAX_FILAS + 50:
                        return None, f'El archivo supera el máximo permitido de {IMPORT_MAX_FILAS} filas.'
                    filas.append(['' if c is None else str(c).strip() for c in row])
                return filas, None
            finally:
                wb.close()
        except Exception:
            return None, 'No se pudo leer el archivo Excel (.xlsx). Verifique que sea un libro válido sin contraseña.'

    # Validación estricta para .csv
    if b'\x00' in raw_bytes:
        return None, 'Archivo .csv rechazado: contiene bytes nulos (archivo binario o renombrado).'

    muestra_inicio = raw_bytes[:512].lstrip()
    muestra_inicio_lower = muestra_inicio.lower()
    for firma in IMPORT_FIRMAS_PROHIBIDAS_CSV:
        if muestra_inicio.startswith(firma) or muestra_inicio_lower.startswith(firma.lower()):
            return None, 'Archivo .csv rechazado: el contenido corresponde a un binario, documento o script no permitido.'

    try:
        texto = raw_bytes.decode('utf-8-sig')
    except UnicodeDecodeError:
        try:
            texto = raw_bytes.decode('latin-1')
        except UnicodeDecodeError:
            return None, 'No se pudo decodificar el archivo .csv como texto válido (UTF-8).'

    # Verificar caracteres de control binarios no imprimibles
    for ch in texto[:8192]:
        code = ord(ch)
        if code < 32 and ch not in ('\r', '\n', '\t'):
            return None, 'Archivo .csv rechazado: contiene caracteres binarios de control.'

    texto_lower = texto.lower()
    if '<script' in texto_lower or '</script>' in texto_lower or '<?php' in texto_lower or 'javascript:' in texto_lower:
        return None, 'Archivo .csv rechazado: contiene etiquetas o código de script no permitido.'

    lineas_no_vacias = [ln for ln in texto.splitlines() if ln.strip()]
    if not lineas_no_vacias:
        return None, 'El archivo .csv no contiene filas.'

    primera_linea = lineas_no_vacias[0]
    delimitador = ';' if primera_linea.count(';') > primera_linea.count(',') else ','

    try:
        lector = csv.reader(io.StringIO(texto), delimiter=delimitador)
        filas = []
        for idx, row in enumerate(lector, start=1):
            if idx > IMPORT_MAX_FILAS + 50:
                return None, f'El archivo supera el máximo permitido de {IMPORT_MAX_FILAS} filas.'
            filas.append([str(c).strip() for c in row])
        return filas, None
    except csv.Error:
        return None, 'Formato CSV inválido. Verifique comillas y delimitadores.'


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente / Coordinador) está autorizado para gestionar usuarios y asignar roles.'
)
def usuario_list(request):
    """CRUD completo de Usuarios y Perfiles de Acceso (Exclusivo Administrador)."""
    if request.method == 'POST':
        accion_post = request.POST.get('accion_post', 'crear')
        if accion_post == 'toggle_estado':
            uid_raw = (request.POST.get('usuario_id') or '').strip()
            if not uid_raw.isdigit():
                messages.error(request, 'Identificador de usuario inválido.')
                return redirect('core:usuario_list')
            u_target = get_object_or_404(Usuario, pk=int(uid_raw))
            if u_target.pk != request.user.pk:
                estado_ant = u_target.is_active
                u_target.is_active = not u_target.is_active
                u_target.activo_sistema = u_target.is_active
                u_target.save()
                registrar_auditoria(
                    request.user,
                    'Cambio de estado de cuenta de usuario',
                    f'Usuario {u_target.username}',
                    valores_anteriores={'activo': estado_ant},
                    valores_nuevos={'activo': u_target.is_active}
                )
                messages.info(request, f'Estado de {u_target.get_full_name()} actualizado.')
            return redirect('core:usuario_list')

        elif accion_post == 'accion_masiva':
            tipo_masivo = request.POST.get('tipo_masivo', '').strip()
            raw_ids = request.POST.getlist('usuario_ids')
            ids_validos = []
            for raw_id in raw_ids:
                try:
                    ids_validos.append(int(raw_id))
                except (TypeError, ValueError):
                    continue

            objetivos = list(
                Usuario.objects.filter(pk__in=ids_validos).exclude(pk=request.user.pk)
            )
            if not objetivos:
                messages.warning(request, 'Seleccione al menos un usuario (distinto de su propia cuenta) para aplicar la acción masiva.')
                return redirect('core:usuario_list')

            if tipo_masivo == 'cambiar_rol':
                nuevo_rol = request.POST.get('nuevo_rol_masivo', '').strip()
                roles_validos = dict(Usuario.Rol.choices)
                if nuevo_rol not in roles_validos:
                    messages.error(request, 'El rol seleccionado para el cambio masivo no es válido.')
                    return redirect('core:usuario_list')
                afectados = []
                with transaction.atomic():
                    for u_obj in objetivos:
                        rol_ant = u_obj.rol
                        u_obj.rol = nuevo_rol
                        if nuevo_rol == Usuario.Rol.QUIMICO_FARMACEUTICO and not u_obj.pin_seguridad:
                            u_obj.pin_seguridad = make_password(_pin_qf_por_defecto())
                        u_obj.save()
                        afectados.append({'username': u_obj.username, 'rol_anterior': rol_ant, 'rol_nuevo': nuevo_rol})
                    registrar_auditoria(
                        request.user,
                        'Acción masiva: Cambio de rol de usuarios',
                        f'{len(afectados)} usuario(s) → {roles_validos[nuevo_rol]}',
                        valores_nuevos={'rol_nuevo': nuevo_rol, 'cantidad': len(afectados), 'usuarios': afectados}
                    )
                messages.success(
                    request,
                    f'Rol actualizado a "{roles_validos[nuevo_rol]}" para {len(afectados)} usuario(s).'
                )
                return redirect('core:usuario_list')

            elif tipo_masivo in ('activar', 'desactivar'):
                activar = tipo_masivo == 'activar'
                afectados = []
                with transaction.atomic():
                    for u_obj in objetivos:
                        u_obj.is_active = activar
                        u_obj.activo_sistema = activar
                        u_obj.save()
                        afectados.append(u_obj.username)
                    accion_txt = 'Activación masiva de cuentas' if activar else 'Desactivación masiva de cuentas'
                    registrar_auditoria(
                        request.user,
                        f'Acción masiva: {accion_txt}',
                        f'{len(afectados)} usuario(s)',
                        valores_nuevos={'activo': activar, 'cantidad': len(afectados), 'usuarios': afectados}
                    )
                verbo = 'activada(s)' if activar else 'desactivada(s)'
                messages.success(request, f'{len(afectados)} cuenta(s) {verbo} correctamente.')
                return redirect('core:usuario_list')

            messages.error(request, 'Acción masiva no reconocida.')
            return redirect('core:usuario_list')

        elif accion_post == 'editar_usuario':
            uid_raw = (request.POST.get('usuario_id') or '').strip()
            if not uid_raw.isdigit():
                messages.error(request, 'Identificador de usuario inválido.')
                return redirect('core:usuario_list')
            u_target = get_object_or_404(Usuario, pk=int(uid_raw))
            rut_edit = request.POST.get('rut', u_target.rut).strip()
            first_name_edit = request.POST.get('first_name', '').strip()
            last_name_edit = request.POST.get('last_name', '').strip()
            email_edit = request.POST.get('email', '').strip()
            telefono_edit = request.POST.get('telefono', '').strip()[:15]
            seccion_edit_raw = request.POST.get('seccion', '').strip()[:60]
            nuevo_rol = request.POST.get('rol', u_target.rol).strip()
            estado_edit = request.POST.get('estado', '').strip()
            nueva_password = request.POST.get('nueva_password', '').strip()
            nuevo_pin = request.POST.get('nuevo_pin_seguridad', '').strip()

            if not first_name_edit or not last_name_edit:
                messages.error(request, 'Los campos Nombres y Apellidos son obligatorios.')
                return redirect('core:usuario_list')
            if nuevo_pin and len(nuevo_pin) < 4:
                messages.error(request, 'El PIN de firma de controlados debe tener al menos 4 caracteres.')
                return redirect('core:usuario_list')
            if not validar_rut(rut_edit):
                messages.error(request, 'El RUT ingresado al editar el usuario no es válido.')
                return redirect('core:usuario_list')
            if email_edit:
                try:
                    validate_email(email_edit)
                except ValidationError:
                    messages.error(request, f'El correo institucional "{email_edit}" no tiene un formato válido.')
                    return redirect('core:usuario_list')
                if Usuario.objects.exclude(pk=u_target.pk).filter(email__iexact=email_edit).exists():
                    messages.error(request, f'Ya existe otro funcionario registrado con el correo "{email_edit}".')
                    return redirect('core:usuario_list')
            if nuevo_rol not in dict(Usuario.Rol.choices):
                messages.error(request, 'El cargo / rol seleccionado no es válido.')
                return redirect('core:usuario_list')

            rut_fmt = formatear_rut(rut_edit)
            if Usuario.objects.exclude(pk=u_target.pk).filter(rut=rut_fmt).exists():
                messages.error(request, f'Ya existe otro funcionario registrado con el RUT {rut_fmt}.')
                return redirect('core:usuario_list')

            # Resolver nombre canónico de sección desde SeccionCurso (o vacío para Sin sección)
            seccion_final = ''
            if seccion_edit_raw:
                sec_obj = SeccionCurso.objects.filter(nombre__iexact=seccion_edit_raw).first()
                if sec_obj:
                    seccion_final = sec_obj.nombre
                elif seccion_edit_raw.lower() == (u_target.seccion or '').lower():
                    seccion_final = u_target.seccion
                else:
                    messages.error(request, f'La sección "{seccion_edit_raw}" no existe en el catálogo de secciones.')
                    return redirect('core:usuario_list')

            try:
                ant = {
                    'rut': u_target.rut,
                    'nombre': u_target.get_full_name(),
                    'telefono': u_target.telefono,
                    'email': u_target.email,
                    'seccion': u_target.seccion,
                    'rol': u_target.rol,
                    'activo': u_target.is_active,
                }
                u_target.rut = rut_fmt
                u_target.first_name = first_name_edit
                u_target.last_name = last_name_edit
                u_target.telefono = telefono_edit
                u_target.email = email_edit
                u_target.seccion = seccion_final
                u_target.rol = nuevo_rol
                if u_target.pk != request.user.pk and estado_edit in ('activo', 'inactivo'):
                    u_target.is_active = (estado_edit == 'activo')
                    u_target.activo_sistema = u_target.is_active
                pin_cambiado = False
                if u_target.rol == Usuario.Rol.QUIMICO_FARMACEUTICO:
                    if nuevo_pin:
                        u_target.pin_seguridad = make_password(nuevo_pin)
                        pin_cambiado = True
                    elif not u_target.pin_seguridad:
                        u_target.pin_seguridad = make_password(_pin_qf_por_defecto())
                password_cambiada = False
                if nueva_password:
                    u_target.set_password(nueva_password)
                    password_cambiada = True
                u_target.save()
                if password_cambiada and u_target.pk == request.user.pk:
                    update_session_auth_hash(request, u_target)
                registrar_auditoria(
                    request.user,
                    'Edición de usuario y asignación de rol',
                    f'Usuario {u_target.username}',
                    valores_anteriores=ant,
                    valores_nuevos={
                        'rut': u_target.rut,
                        'nombre': u_target.get_full_name(),
                        'telefono': u_target.telefono,
                        'email': u_target.email,
                        'seccion': u_target.seccion,
                        'rol': u_target.rol,
                        'activo': u_target.is_active,
                        'password_actualizada': password_cambiada,
                        'pin_actualizado': pin_cambiado,
                    }
                )
                cambios_seg = []
                if password_cambiada:
                    cambios_seg.append('contraseña')
                if pin_cambiado:
                    cambios_seg.append('PIN de controlados')
                extra_msg = f' (incluyendo actualización de {" y ".join(cambios_seg)})' if cambios_seg else ''
                messages.success(request, f'Datos de {u_target.get_full_name()} actualizados correctamente{extra_msg}.')
            except Exception:
                logger.exception('Error inesperado al actualizar usuario %s', u_target.pk)
                messages.error(request, 'No fue posible actualizar los datos del usuario. Verifique la información e intente nuevamente.')
            return redirect('core:usuario_list')

        elif accion_post == 'eliminar_usuario':
            uid_raw = (request.POST.get('usuario_id') or '').strip()
            if not uid_raw.isdigit():
                messages.error(request, 'Identificador de usuario inválido.')
                return redirect('core:usuario_list')
            u_target = get_object_or_404(Usuario, pk=int(uid_raw))
            if u_target.pk != request.user.pk and u_target.username not in ('admin', 'qf_suazo', 'tecnico_alvarez', 'enfermera_gonzalez'):
                uname = u_target.username
                nombre_c = u_target.get_full_name()
                try:
                    u_target.delete()
                except ProtectedError:
                    messages.error(
                        request,
                        f'No se puede eliminar físicamente a {nombre_c} porque posee movimientos o registros clínicos históricos. Desactive su cuenta desde "Editar".'
                    )
                    return redirect('core:usuario_list')
                registrar_auditoria(
                    request.user,
                    'Eliminación de cuenta de usuario',
                    f'Usuario {uname} ({nombre_c})',
                    valores_anteriores={'username': uname},
                    valores_nuevos={}
                )
                messages.warning(request, f'Usuario {nombre_c} eliminado del sistema.')
            else:
                messages.error(request, 'No se puede eliminar una cuenta base de simulación o el usuario en sesión.')
            return redirect('core:usuario_list')

        # Acción por defecto: crear funcionario
        rut = request.POST.get('rut', '').strip()
        username = request.POST.get('username', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        telefono = request.POST.get('telefono', '').strip()[:15]
        seccion_raw = request.POST.get('seccion', '').strip()[:60]
        rol_nuevo = request.POST.get('rol', Usuario.Rol.TECNICO_FARMACIA).strip()
        usar_rut_pass = request.POST.get('usar_rut_como_password') == 'on'
        pin_inicial = request.POST.get('pin_seguridad', '').strip()

        email_error = None
        if email:
            try:
                validate_email(email)
            except ValidationError:
                email_error = f'El correo institucional "{email}" no tiene un formato válido.'
            else:
                if Usuario.objects.filter(email__iexact=email).exists():
                    email_error = f'Ya existe un funcionario registrado con el correo "{email}".'

        if not username or not first_name or not last_name:
            messages.error(request, 'Complete los campos obligatorios: Usuario, Nombres y Apellidos.')
        elif email_error:
            messages.error(request, email_error)
        elif rol_nuevo not in dict(Usuario.Rol.choices):
            messages.error(request, 'El rol seleccionado no es válido.')
        elif not validar_rut(rut):
            messages.error(request, 'El RUT ingresado no es válido.')
        elif Usuario.objects.filter(username__iexact=username).exists():
            messages.error(request, f'El nombre de usuario "{username}" ya se encuentra registrado.')
        elif Usuario.objects.filter(rut=formatear_rut(rut)).exists():
            messages.error(request, f'Ya existe un funcionario registrado con el RUT {formatear_rut(rut)}.')
        elif rol_nuevo == Usuario.Rol.QUIMICO_FARMACEUTICO and pin_inicial and len(pin_inicial) < 4:
            messages.error(request, 'El PIN de firma de controlados debe tener al menos 4 caracteres.')
        else:
            password_final = limpiar_rut(rut) if usar_rut_pass else request.POST.get('password', '').strip()
            if not password_final:
                messages.error(request, 'Debe ingresar una contraseña inicial o marcar el uso del RUT como contraseña.')
            else:
                try:
                    seccion_canonica = ''
                    if seccion_raw:
                        sec_obj = SeccionCurso.objects.filter(nombre__iexact=seccion_raw).first()
                        if sec_obj:
                            seccion_canonica = sec_obj.nombre
                        else:
                            sec_obj = SeccionCurso.objects.create(nombre=seccion_raw, activa=True)
                            seccion_canonica = sec_obj.nombre
                    nuevo_usr = Usuario.objects.create_user(
                        username=username,
                        password=password_final,
                        rut=formatear_rut(rut),
                        first_name=first_name,
                        last_name=last_name,
                        email=email,
                        telefono=telefono,
                        seccion=seccion_canonica,
                        rol=rol_nuevo,
                    )
                    if nuevo_usr.rol == Usuario.Rol.QUIMICO_FARMACEUTICO:
                        nuevo_usr.pin_seguridad = make_password(pin_inicial or _pin_qf_por_defecto())
                        nuevo_usr.save(update_fields=['pin_seguridad'])
                    registrar_auditoria(
                        request.user,
                        'Creación de cuenta de usuario',
                        f'Usuario {nuevo_usr.username} ({nuevo_usr.get_rol_display()})',
                        valores_nuevos={
                            'username': nuevo_usr.username,
                            'rut': nuevo_usr.rut,
                            'telefono': nuevo_usr.telefono,
                            'seccion': nuevo_usr.seccion,
                            'rol': nuevo_usr.rol,
                            'password_desde_rut': usar_rut_pass,
                            'pin_personalizado': bool(
                                nuevo_usr.rol == Usuario.Rol.QUIMICO_FARMACEUTICO and pin_inicial
                            ),
                        }
                    )
                    extra_pwd = ' (contraseña inicial = RUT sin puntos ni guion)' if usar_rut_pass else ''
                    messages.success(request, f'Usuario {nuevo_usr.get_full_name()} creado correctamente{extra_pwd}.')
                    return redirect('core:usuario_list')
                except Exception:
                    logger.exception('Error inesperado al crear cuenta de usuario')
                    messages.error(request, 'No fue posible crear el usuario. Verifique que los datos no estén duplicados e intente nuevamente.')

    # Filtros GET
    q = request.GET.get('q', '').strip()
    seccion_filtro = request.GET.get('seccion', '').strip()
    rol_filtro = request.GET.get('rol', '').strip()
    estado_filtro = request.GET.get('estado', '').strip()

    usuarios_qs = Usuario.objects.all()
    total_usuarios = usuarios_qs.count()

    if q:
        q_filter = (
            Q(username__icontains=q)
            | Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(rut__icontains=q)
            | Q(email__icontains=q)
            | Q(seccion__icontains=q)
        )
        if validar_rut(q):
            q_filter |= Q(rut=formatear_rut(q))
        usuarios_qs = usuarios_qs.filter(q_filter)

    if seccion_filtro == '__sin_seccion__':
        usuarios_qs = usuarios_qs.filter(Q(seccion='') | Q(seccion__isnull=True))
    elif seccion_filtro:
        usuarios_qs = usuarios_qs.filter(seccion__iexact=seccion_filtro)

    if rol_filtro in dict(Usuario.Rol.choices):
        usuarios_qs = usuarios_qs.filter(rol=rol_filtro)
    else:
        rol_filtro = ''

    if estado_filtro == 'activo':
        usuarios_qs = usuarios_qs.filter(is_active=True)
    elif estado_filtro == 'inactivo':
        usuarios_qs = usuarios_qs.filter(is_active=False)
    else:
        estado_filtro = ''

    usuarios = usuarios_qs.order_by('rol', 'seccion', 'last_name', 'first_name')

    # Catálogo dinámico de Secciones / Cursos con conteo de usuarios asignados
    conteo_por_seccion = {}
    for row in Usuario.objects.exclude(seccion='').values('seccion').annotate(total=Count('id')):
        clave = (row['seccion'] or '').strip().lower()
        conteo_por_seccion[clave] = conteo_por_seccion.get(clave, 0) + row['total']

    secciones_curso = list(SeccionCurso.objects.all().order_by('nombre'))
    for sec in secciones_curso:
        sec.num_usuarios = conteo_por_seccion.get(sec.nombre.lower(), 0)

    secciones_activas = [s for s in secciones_curso if s.activa]
    secciones_disponibles = [s.nombre for s in secciones_curso]
    hay_sin_seccion = Usuario.objects.filter(Q(seccion='') | Q(seccion__isnull=True)).exists()
    import_errores = request.session.pop('import_curso_errores', None)
    seccion_feedback = request.session.pop('seccion_feedback', None)

    return render(request, 'core/usuario_list.html', {
        'usuarios': usuarios,
        'total_usuarios': total_usuarios,
        'roles': Usuario.Rol.choices,
        'secciones_curso': secciones_curso,
        'secciones_activas': secciones_activas,
        'secciones_disponibles': secciones_disponibles,
        'hay_sin_seccion': hay_sin_seccion,
        'q': q,
        'seccion_filtro': seccion_filtro,
        'rol_filtro': rol_filtro,
        'estado_filtro': estado_filtro,
        'filtros_activos': bool(q or seccion_filtro or rol_filtro or estado_filtro),
        'import_errores': import_errores,
        'seccion_feedback': seccion_feedback,
        'abrir_modal_secciones': request.GET.get('modal') == 'secciones',
    })


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede crear secciones o cursos.'
)
def seccion_crear(request):
    """Crea una nueva Sección / Curso validando unicidad sin distinción de mayúsculas."""
    url_destino = f"{reverse('core:usuario_list')}?modal=secciones"
    if request.method != 'POST':
        return redirect(url_destino)

    nombre = request.POST.get('nombre', '').strip()[:60]
    descripcion = request.POST.get('descripcion', '').strip()[:180]
    activa = request.POST.get('activa', 'on') == 'on'

    if not nombre:
        msg = 'El nombre de la sección / curso es obligatorio.'
        messages.error(request, msg)
        request.session['seccion_feedback'] = {'tipo': 'danger', 'texto': msg}
        return redirect(url_destino)

    if SeccionCurso.objects.filter(nombre__iexact=nombre).exists():
        msg = f'Ya existe una sección registrada con el nombre "{nombre}" (sin distinguir mayúsculas/minúsculas).'
        messages.error(request, msg)
        request.session['seccion_feedback'] = {'tipo': 'danger', 'texto': msg}
        return redirect(url_destino)

    sec = SeccionCurso.objects.create(nombre=nombre, descripcion=descripcion, activa=activa)
    registrar_auditoria(
        request.user,
        'Creación de Sección / Curso',
        f'Sección {sec.nombre}',
        valores_nuevos={
            'nombre': sec.nombre,
            'descripcion': sec.descripcion,
            'activa': sec.activa,
        }
    )
    msg = f'Sección "{sec.nombre}" creada correctamente.'
    messages.success(request, msg)
    request.session['seccion_feedback'] = {'tipo': 'success', 'texto': msg}
    return redirect(url_destino)


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede editar o renombrar secciones.'
)
@transaction.atomic
def seccion_editar(request, pk):
    """Edita/renombra cualquier Sección / Curso y propaga el cambio a todos sus usuarios."""
    url_destino = f"{reverse('core:usuario_list')}?modal=secciones"
    if request.method != 'POST':
        return redirect(url_destino)

    sec = get_object_or_404(SeccionCurso, pk=pk)
    nuevo_nombre = request.POST.get('nombre', '').strip()[:60]
    nueva_desc = request.POST.get('descripcion', '').strip()[:180]
    nueva_activa = request.POST.get('activa') == 'on'

    if not nuevo_nombre:
        msg = 'El nombre de la sección no puede quedar vacío.'
        messages.error(request, msg)
        request.session['seccion_feedback'] = {'tipo': 'danger', 'texto': msg}
        return redirect(url_destino)

    if SeccionCurso.objects.exclude(pk=sec.pk).filter(nombre__iexact=nuevo_nombre).exists():
        msg = f'No se pudo renombrar: ya existe otra sección llamada "{nuevo_nombre}".'
        messages.error(request, msg)
        request.session['seccion_feedback'] = {'tipo': 'danger', 'texto': msg}
        return redirect(url_destino)

    nombre_ant = sec.nombre
    ant = {
        'nombre': sec.nombre,
        'descripcion': sec.descripcion,
        'activa': sec.activa,
    }
    sec.nombre = nuevo_nombre
    sec.descripcion = nueva_desc
    sec.activa = nueva_activa
    sec.save()

    usuarios_actualizados = 0
    if nombre_ant != nuevo_nombre:
        usuarios_actualizados = Usuario.objects.filter(seccion__iexact=nombre_ant).update(seccion=nuevo_nombre)

    registrar_auditoria(
        request.user,
        'Edición de Sección / Curso',
        f'Sección {nombre_ant} → {sec.nombre}' if nombre_ant != sec.nombre else f'Sección {sec.nombre}',
        valores_anteriores=ant,
        valores_nuevos={
            'nombre': sec.nombre,
            'descripcion': sec.descripcion,
            'activa': sec.activa,
            'usuarios_actualizados': usuarios_actualizados,
        }
    )

    if nombre_ant != nuevo_nombre:
        msg = (
            f'Sección "{nombre_ant}" renombrada a "{sec.nombre}". '
            f'Se actualizaron automáticamente {usuarios_actualizados} usuario(s).'
        )
    else:
        msg = f'Sección "{sec.nombre}" actualizada correctamente.'
    messages.success(request, msg)
    request.session['seccion_feedback'] = {'tipo': 'success', 'texto': msg}
    return redirect(url_destino)


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede eliminar secciones o cursos.'
)
@transaction.atomic
def seccion_eliminar(request, pk):
    """Elimina una Sección / Curso reasignando sus usuarios a Sin sección (nunca borra usuarios)."""
    url_destino = f"{reverse('core:usuario_list')}?modal=secciones"
    if request.method != 'POST':
        return redirect(url_destino)

    sec = get_object_or_404(SeccionCurso, pk=pk)
    nombre_eliminado = sec.nombre
    usuarios_reasignados = Usuario.objects.filter(seccion__iexact=nombre_eliminado).update(seccion='')
    sec.delete()

    registrar_auditoria(
        request.user,
        'Eliminación de Sección / Curso',
        f'Sección {nombre_eliminado}',
        valores_anteriores={'nombre': nombre_eliminado},
        valores_nuevos={'usuarios_reasignados_sin_seccion': usuarios_reasignados}
    )

    if usuarios_reasignados > 0:
        msg = (
            f'Sección "{nombre_eliminado}" eliminada. '
            f'{usuarios_reasignados} usuario(s) fueron reasignados a "Sin sección" sin borrar sus cuentas.'
        )
    else:
        msg = f'Sección "{nombre_eliminado}" eliminada correctamente.'
    messages.warning(request, msg)
    request.session['seccion_feedback'] = {'tipo': 'warning', 'texto': msg}
    return redirect(url_destino)


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede descargar plantillas de importación de cursos.'
)
def usuario_descargar_plantilla(request, formato):
    """Descarga plantilla oficial (.csv o .xlsx) para importación masiva de cursos."""
    formato = (formato or '').lower().strip()
    ejemplos = [
        ['20.123.456-5', 'Camila Andrea', 'Rojas Muñoz', 'camila.rojas@inacapmail.cl', '+56981234567', 'AP-N4-C1', 'tecnico'],
        ['21.234.567-9', 'Matías Ignacio', 'Fuentes Díaz', 'matias.fuentes@inacapmail.cl', '+56987654321', 'AP-N4-C1', 'quimico'],
    ]

    if formato == 'csv':
        response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
        response['Content-Disposition'] = 'attachment; filename="plantilla_curso_cesfam.csv"'
        response.write('\ufeff')
        writer = csv.writer(response)
        writer.writerow(list(IMPORT_COLUMNAS_REQUERIDAS))
        for fila in ejemplos:
            writer.writerow(fila)
        return response

    if formato == 'xlsx':
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Estudiantes'
        header_fill = PatternFill(start_color='B91C1C', end_color='B91C1C', fill_type='solid')
        header_font = Font(color='FFFFFF', bold=True)

        ws.append(list(IMPORT_COLUMNAS_REQUERIDAS))
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center')

        for fila in ejemplos:
            ws.append(fila)

        anchos = [16, 22, 22, 30, 16, 16, 16]
        for idx, ancho in enumerate(anchos, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(idx)].width = ancho

        ws_info = wb.create_sheet(title='Instrucciones')
        ws_info.append(['Campo', 'Obligatorio', 'Valores permitidos / Formato'])
        for cell in ws_info[1]:
            cell.fill = header_fill
            cell.font = header_font
        ws_info.append(['rut', 'Sí', 'RUT chileno válido con dígito verificador (ej: 20.123.456-5)'])
        ws_info.append(['nombres', 'Sí', 'Nombres del estudiante o funcionario'])
        ws_info.append(['apellidos', 'Sí', 'Apellidos del estudiante o funcionario'])
        ws_info.append(['correo', 'No', 'Correo institucional (opcional, ej: nombre@inacapmail.cl)'])
        ws_info.append(['telefono', 'No', 'Teléfono de contacto (opcional, ej: +56912345678)'])
        ws_info.append(['seccion', 'No', 'Sección / Curso (ej: AP-N4-C1, Sección 001D)'])
        ws_info.append(['rol', 'Sí', 'tecnico | quimico | clinico | admin'])
        ws_info.append(['Contraseña inicial', 'Automática', 'Se asigna el RUT sin puntos ni guion (ej: 201234565)'])
        ws_info.column_dimensions['A'].width = 22
        ws_info.column_dimensions['B'].width = 15
        ws_info.column_dimensions['C'].width = 62

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        response = HttpResponse(
            buf.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="plantilla_curso_cesfam.xlsx"'
        return response

    messages.error(request, 'Formato de plantilla no soportado. Use CSV o XLSX.')
    return redirect('core:usuario_list')


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede importar cursos masivamente.'
)
def usuario_importar_curso(request):
    """Importación masiva segura (.csv / .xlsx) con validación estricta previa y transacción atómica."""
    if request.method != 'POST':
        return redirect('core:usuario_list')

    archivo = request.FILES.get('archivo_curso')
    if not archivo:
        messages.error(request, 'Debe seleccionar un archivo .csv o .xlsx para importar.')
        return redirect('core:usuario_list')

    seccion_defecto = request.POST.get('seccion_defecto', '').strip()[:60]
    filas, error_archivo = _extraer_filas_archivo_curso(archivo)
    if error_archivo:
        request.session['import_curso_errores'] = [error_archivo]
        messages.error(request, f'Archivo rechazado por validación de seguridad: {error_archivo}')
        return redirect('core:usuario_list')

    # Ubicar primera fila no vacía como encabezados
    idx_header = None
    for i, fila in enumerate(filas):
        if any(c.strip() for c in fila):
            idx_header = i
            break

    if idx_header is None:
        err = 'El archivo no contiene encabezados ni registros.'
        request.session['import_curso_errores'] = [err]
        messages.error(request, err)
        return redirect('core:usuario_list')

    headers_norm = [_normalizar_encabezado(h) for h in filas[idx_header]]
    mapa_cols = {h: idx for idx, h in enumerate(headers_norm) if h}
    faltantes = [col for col in IMPORT_COLUMNAS_REQUERIDAS if col not in mapa_cols]
    if faltantes:
        err = (
            f'Faltan columnas obligatorias en el encabezado: {", ".join(faltantes)}. '
            f'Columnas requeridas: {", ".join(IMPORT_COLUMNAS_REQUERIDAS)}.'
        )
        request.session['import_curso_errores'] = [err]
        messages.error(request, err)
        return redirect('core:usuario_list')

    ruts_bd = {formatear_rut(r) if validar_rut(r) else r for r in Usuario.objects.values_list('rut', flat=True) if r}
    usernames_en_uso = {u.lower() for u in Usuario.objects.values_list('username', flat=True) if u}
    emails_bd = {e.strip().lower() for e in Usuario.objects.values_list('email', flat=True) if e and e.strip()}
    ruts_en_archivo = set()
    emails_en_archivo = set()

    errores = []
    registros_validos = []

    def _celda(row_list, col_name):
        pos = mapa_cols[col_name]
        return row_list[pos].strip() if pos < len(row_list) else ''

    for num_fila, fila in enumerate(filas[idx_header + 1:], start=idx_header + 2):
        if not any(c.strip() for c in fila):
            continue
        if len(registros_validos) >= IMPORT_MAX_FILAS:
            errores.append(f'Se superó el máximo de {IMPORT_MAX_FILAS} estudiantes por archivo.')
            break

        rut_raw = _celda(fila, 'rut')
        nombres = _celda(fila, 'nombres')
        apellidos = _celda(fila, 'apellidos')
        correo = _celda(fila, 'correo')
        telefono = _celda(fila, 'telefono')
        seccion = _celda(fila, 'seccion') or seccion_defecto
        rol_raw = _celda(fila, 'rol')

        errores_fila = []

        # Bloqueo de inyección de fórmulas en celdas
        for campo_nom, valor_c, permitir_mas in (
            ('rut', rut_raw, False),
            ('nombres', nombres, False),
            ('apellidos', apellidos, False),
            ('correo', correo, False),
            ('telefono', telefono, True),
            ('seccion', seccion, False),
            ('rol', rol_raw, False),
        ):
            if _tiene_inyeccion_formula(valor_c, permitir_mas=permitir_mas):
                errores_fila.append(f'valor sospechoso/fórmula no permitida en "{campo_nom}"')

        if not rut_raw:
            errores_fila.append('RUT vacío')
        elif not validar_rut(rut_raw):
            errores_fila.append(f'RUT chileno inválido ("{rut_raw}")')
        else:
            rut_fmt = formatear_rut(rut_raw)
            if rut_fmt in ruts_en_archivo:
                errores_fila.append(f'RUT duplicado dentro del archivo ({rut_fmt})')
            elif rut_fmt in ruts_bd:
                errores_fila.append(f'RUT ya registrado en el sistema ({rut_fmt})')
            else:
                ruts_en_archivo.add(rut_fmt)

        if not nombres:
            errores_fila.append('nombres vacío')
        elif len(nombres) > 150:
            errores_fila.append('nombres supera 150 caracteres')

        if not apellidos:
            errores_fila.append('apellidos vacío')
        elif len(apellidos) > 150:
            errores_fila.append('apellidos supera 150 caracteres')

        if correo:
            try:
                validate_email(correo)
            except ValidationError:
                errores_fila.append(f'correo inválido ("{correo}")')
            else:
                correo_low = correo.lower()
                if correo_low in emails_en_archivo:
                    errores_fila.append(f'correo duplicado dentro del archivo ("{correo}")')
                elif correo_low in emails_bd:
                    errores_fila.append(f'correo ya registrado en el sistema ("{correo}")')
                else:
                    emails_en_archivo.add(correo_low)

        if len(telefono) > 15:
            errores_fila.append('teléfono supera 15 caracteres')

        if len(seccion) > 60:
            errores_fila.append('sección supera 60 caracteres')

        rol_norm = _normalizar_texto_ascii(rol_raw).lower()
        rol_codigo = IMPORT_ROLES_ALIAS.get(rol_norm)
        if not rol_codigo:
            errores_fila.append(
                f'rol inválido ("{rol_raw}"). Use: tecnico, quimico, clinico o admin'
            )

        if errores_fila:
            errores.append(f'Fila {num_fila}: ' + '; '.join(errores_fila) + '.')
        else:
            rut_fmt = formatear_rut(rut_raw)
            rut_limpio = limpiar_rut(rut_fmt)
            registros_validos.append({
                'rut': rut_fmt,
                'rut_limpio': rut_limpio,
                'nombres': nombres,
                'apellidos': apellidos,
                'correo': correo,
                'telefono': telefono,
                'seccion': seccion,
                'rol': rol_codigo,
            })

    if not registros_validos and not errores:
        errores.append('El archivo no contiene filas de estudiantes para importar.')

    if errores:
        request.session['import_curso_errores'] = errores[:25]
        resumen = f'Importación cancelada: se detectaron {len(errores)} error(es). No se creó ningún usuario.'
        messages.error(request, resumen)
        return redirect('core:usuario_list')

    creados = []
    secciones_creadas = set()
    try:
        with transaction.atomic():
            for reg in registros_validos:
                username = _generar_username_disponible(
                    reg['nombres'], reg['apellidos'], reg['rut_limpio'], usernames_en_uso
                )
                sec_final = ''
                if reg['seccion']:
                    sec_cat = SeccionCurso.objects.filter(nombre__iexact=reg['seccion']).first()
                    if sec_cat:
                        sec_final = sec_cat.nombre
                    else:
                        sec_cat = SeccionCurso.objects.create(nombre=reg['seccion'][:60], activa=True)
                        sec_final = sec_cat.nombre
                nuevo_usr = Usuario.objects.create_user(
                    username=username,
                    password=reg['rut_limpio'],
                    rut=reg['rut'],
                    first_name=reg['nombres'],
                    last_name=reg['apellidos'],
                    email=reg['correo'],
                    telefono=reg['telefono'],
                    seccion=sec_final,
                    rol=reg['rol'],
                )
                if nuevo_usr.rol == Usuario.Rol.QUIMICO_FARMACEUTICO:
                    nuevo_usr.pin_seguridad = make_password(_pin_qf_por_defecto())
                    nuevo_usr.save(update_fields=['pin_seguridad'])
                creados.append(nuevo_usr.username)
                if sec_final:
                    secciones_creadas.add(sec_final)

            registrar_auditoria(
                request.user,
                'Importación masiva de curso (CSV/XLSX)',
                f'Archivo {os.path.basename(archivo.name)} ({len(creados)} cuentas)',
                valores_nuevos={
                    'archivo': os.path.basename(archivo.name),
                    'cantidad_creados': len(creados),
                    'secciones': sorted(secciones_creadas),
                    'usuarios': creados[:30],
                }
            )
    except Exception:
        logger.exception('Error inesperado durante la importación masiva de curso')
        request.session['import_curso_errores'] = ['Error inesperado durante el guardado en base de datos. Verifique el archivo e intente nuevamente.']
        messages.error(request, 'No se pudo completar la importación. Se revirtieron todos los cambios.')
        return redirect('core:usuario_list')

    messages.success(
        request,
        f'Se importaron {len(creados)} estudiante(s) correctamente desde "{os.path.basename(archivo.name)}". '
        f'Contraseña inicial asignada: RUT sin puntos ni guion.'
    )
    return redirect('core:usuario_list')


def api_health(request):
    """Endpoint de salud asistencial con verificación real de conectividad a base de datos."""
    from django.db import connection
    try:
        connection.ensure_connection()
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
        return JsonResponse({
            'status': 'HEALTHY',
            'service': 'CESFAM Farmacia Asistencial APS',
            'db_connected': True,
            'fefo_engine': 'ACTIVE',
            'copago': 0,
        }, status=200)
    except Exception:
        return JsonResponse({
            'status': 'UNHEALTHY',
            'service': 'CESFAM Farmacia Asistencial APS',
            'db_connected': False,
        }, status=503)


@rol_requerido(
    'admin',
    motivo='Exclusivo Administrador (Docente): Solo el coordinador del simulador puede reiniciar el escenario de datos.'
)
@transaction.atomic
def reiniciar_escenario(request):
    """
    Restaura los datos base de simulación (inventario, lotes, recetas, carros y GES)
    manteniendo intactas todas las cuentas de Usuario y sus contraseñas.
    """
    if request.method != 'POST':
        return redirect('core:dashboard')

    from controlados.models import LibroControlados
    from dispensacion.models import (
        DetalleDispensacion, Dispensacion, DetalleReceta, Receta, TerceroAutorizado
    )
    from ges.models import CuotaGES, InscripcionGES, CanastaGES, PatologiaGES
    from carros_clinicos.models import (
        ConsumoCarroClinico, ReposicionCarro, PlantillaItemCarro, CarroClinico
    )
    from farmacia.models import (
        DetalleOrdenAbastecimiento, OrdenAbastecimiento, MovimientoStock,
        Lote, Medicamento, CategoriaMedicamento, Ubicacion
    )

    with LibroControlados.permitir_reinicio_docente():
        LibroControlados.objects.all().delete()
    DetalleDispensacion.objects.all().delete()
    CuotaGES.objects.all().delete()
    Dispensacion.objects.all().delete()
    InscripcionGES.objects.all().delete()
    CanastaGES.objects.all().delete()
    PatologiaGES.objects.all().delete()
    ConsumoCarroClinico.objects.all().delete()
    ReposicionCarro.objects.all().delete()
    PlantillaItemCarro.objects.all().delete()
    CarroClinico.objects.all().delete()
    DetalleOrdenAbastecimiento.objects.all().delete()
    OrdenAbastecimiento.objects.all().delete()
    MovimientoStock.objects.all().delete()
    DetalleReceta.objects.all().delete()
    Receta.objects.all().delete()
    TerceroAutorizado.objects.all().delete()
    Lote.objects.all().delete()
    Medicamento.objects.all().delete()
    CategoriaMedicamento.objects.all().delete()
    Ubicacion.objects.all().delete()
    Paciente.objects.all().delete()
    MedicoPrescriptor.objects.all().delete()
    AlertaSistema.objects.all().delete()
    EscenarioSimulacion.objects.all().delete()

    call_command('seed_cesfam', preservar_usuarios=True)

    registrar_auditoria(
        request.user,
        'Reinicio de Escenario de Simulación',
        'Escenario completo (Inventario, Recetas, Carros, GES)',
        valores_nuevos={'cuentas_usuario_preservadas': True},
    )
    messages.success(
        request,
        'Escenario de simulación reiniciado al estado inicial del taller. Todas las cuentas de usuarios y contraseñas se mantuvieron intactas.'
    )
    return redirect('core:dashboard')


@login_required
def api_simulacion_estado(request):
    """
    Endpoint JSON liviano para sincronización en tiempo real (sin F5)
    del escenario de simulación activo entre sesiones abiertas.
    """
    esc = (
        EscenarioSimulacion.objects.filter(activo=True)
        .only('id', 'nombre', 'actualizado_en')
        .first()
    )
    resp = JsonResponse({
        'escenario_id': esc.id if esc else None,
        'nombre': esc.nombre if esc else None,
        'version': esc.actualizado_en.isoformat() if esc and esc.actualizado_en else 'none',
    })
    resp['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    return resp


@login_required
def api_alertas_marcar_leidas(request):
    """Marca una alerta o todas las alertas no leídas visibles para el rol actual como leídas."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    payload = _parse_ajax_payload(request)
    alerta_id_raw = str(payload.get('alerta_id', '')).strip()

    qs = AlertaSistema.objects.filter(leida=False)
    if getattr(request.user, 'rol', None) == Usuario.Rol.PERSONAL_CLINICO:
        qs = qs.filter(tipo='carro_clinico')

    if alerta_id_raw.isdigit():
        qs.filter(pk=int(alerta_id_raw)).update(leida=True)
    else:
        qs.update(leida=True)

    restantes_qs = AlertaSistema.objects.filter(leida=False)
    if getattr(request.user, 'rol', None) == Usuario.Rol.PERSONAL_CLINICO:
        restantes_qs = restantes_qs.filter(tipo='carro_clinico')

    return JsonResponse({'ok': True, 'restantes': restantes_qs.count()})


def _extraer_ids_post(post_data, campo_lista, campo_legacy=None):
    """Extrae una lista deduplicada de IDs enteros positivos desde request.POST."""
    valores = list(post_data.getlist(campo_lista))
    if campo_legacy:
        val_legacy = (post_data.get(campo_legacy) or '').strip()
        if val_legacy:
            valores.append(val_legacy)
    ids = []
    vistos = set()
    for v in valores:
        s = str(v).strip()
        if s.isdigit():
            num = int(s)
            if num > 0 and num not in vistos:
                vistos.add(num)
                ids.append(num)
    return ids


def _extraer_config_incidencias(post_data, es_incidencias):
    """Valida y normaliza todas las incidencias automáticas seleccionadas en el formulario."""
    from carros_clinicos.models import CarroClinico, PlantillaItemCarro

    simular_quiebre = (post_data.get('simular_quiebre') == 'on') if es_incidencias else False
    simular_alerta_fefo = (post_data.get('simular_alerta_fefo') == 'on') if es_incidencias else False
    simular_consumo_carro = (post_data.get('simular_consumo_carro') == 'on') if es_incidencias else False

    meds_quiebre = []
    if simular_quiebre:
        q_ids = _extraer_ids_post(post_data, 'medicamentos_quiebre', 'medicamento_quiebre')
        if q_ids:
            mapa_q = {m.pk: m for m in Medicamento.objects.filter(pk__in=q_ids, activo=True)}
            meds_quiebre = [mapa_q[mid] for mid in q_ids if mid in mapa_q]
    medicamento_quiebre = meds_quiebre[0] if meds_quiebre else None

    meds_fefo_ids = []
    if simular_alerta_fefo:
        f_ids = _extraer_ids_post(post_data, 'medicamentos_fefo')
        if f_ids:
            activos_f = set(Medicamento.objects.filter(pk__in=f_ids, activo=True).values_list('id', flat=True))
            meds_fefo_ids = [mid for mid in f_ids if mid in activos_f]

    carro_id = None
    carro_item_id = None
    if simular_consumo_carro:
        carro_raw = (post_data.get('carro_incidencia') or '').strip()
        if carro_raw.isdigit():
            carro_obj = CarroClinico.objects.filter(pk=int(carro_raw), activo=True).first()
            if carro_obj:
                carro_id = carro_obj.pk
                item_raw = (post_data.get('carro_item_incidencia') or '').strip()
                if item_raw.isdigit():
                    item_obj = PlantillaItemCarro.objects.filter(
                        pk=int(item_raw),
                        carro=carro_obj,
                        cantidad_requerida__gt=0,
                    ).first()
                    if item_obj:
                        carro_item_id = item_obj.pk

    config_incidencias = {}
    if meds_quiebre:
        config_incidencias['medicamentos_quiebre_ids'] = [m.pk for m in meds_quiebre]
    if meds_fefo_ids:
        config_incidencias['medicamentos_fefo_ids'] = meds_fefo_ids
    if carro_id:
        config_incidencias['carro_id'] = carro_id
    if carro_item_id:
        config_incidencias['carro_item_id'] = carro_item_id

    return (
        simular_quiebre,
        medicamento_quiebre,
        simular_alerta_fefo,
        simular_consumo_carro,
        config_incidencias,
    )


def _contexto_formulario_escenario(escenario=None, form_data=None):
    """Prepara pacientes, recetas, medicamentos, carros, médicos, GES y selecciones para el formulario de escenarios."""
    from django.db.models import Prefetch
    from ges.models import InscripcionGES, PatologiaGES
    from carros_clinicos.models import CarroClinico, PlantillaItemCarro

    pacientes = Paciente.objects.filter(activo=True).prefetch_related(
        Prefetch(
            'inscripciones_ges',
            queryset=InscripcionGES.objects.filter(activa=True).select_related('patologia'),
            to_attr='programas_ges_activos',
        )
    ).order_by('apellido_paterno', 'apellido_materno', 'nombres')

    recetas = (
        Receta.objects.all()
        .select_related('paciente', 'medico')
        .prefetch_related('detalles__medicamento')
        .order_by('-fecha_emision', '-id')
    )
    medicamentos_arsenal = Medicamento.objects.filter(activo=True).order_by('nombre_generico')
    medicos_habilitados = MedicoPrescriptor.objects.filter(habilitado=True).order_by('apellido_paterno')
    patologias_ges = PatologiaGES.objects.filter(activa=True).order_by('codigo')
    carros_clinicos_activos = list(
        CarroClinico.objects.filter(activo=True)
        .prefetch_related(
            Prefetch(
                'plantilla_items',
                queryset=PlantillaItemCarro.objects.filter(cantidad_requerida__gt=0)
                .select_related('medicamento')
                .order_by('medicamento__nombre_generico'),
                to_attr='items_disponibles',
            )
        )
        .order_by('tipo', 'nombre')
    )

    if form_data is not None:
        selected_pacientes_ids = {int(x) for x in form_data.getlist('pacientes') if str(x).isdigit()}
        selected_recetas_ids = {int(x) for x in form_data.getlist('recetas') if str(x).isdigit()}
        nombre_val = form_data.get('nombre', '')
        descripcion_val = form_data.get('descripcion', '')
        modalidad_val = form_data.get('modalidad', EscenarioSimulacion.Modalidad.LIBRE)
        consignas_val = form_data.get('consignas_personalizadas', '')
        mostrar_consigna_val = form_data.get('mostrar_consigna_a_estudiantes') == 'on'
        activo_val = form_data.get('activo') == 'on'
        simular_quiebre_val = form_data.get('simular_quiebre') == 'on'
        medicamentos_quiebre_ids = _extraer_ids_post(form_data, 'medicamentos_quiebre', 'medicamento_quiebre')
        medicamento_quiebre_id = medicamentos_quiebre_ids[0] if medicamentos_quiebre_ids else None
        simular_alerta_fefo_val = form_data.get('simular_alerta_fefo') == 'on'
        medicamentos_fefo_ids = _extraer_ids_post(form_data, 'medicamentos_fefo')
        simular_consumo_carro_val = form_data.get('simular_consumo_carro') == 'on'
        carro_raw = (form_data.get('carro_incidencia') or '').strip()
        carro_incidencia_id = int(carro_raw) if carro_raw.isdigit() else None
        item_raw = (form_data.get('carro_item_incidencia') or '').strip()
        carro_item_incidencia_id = int(item_raw) if item_raw.isdigit() else None
    elif escenario is not None:
        selected_pacientes_ids = set(escenario.pacientes.values_list('id', flat=True))
        selected_recetas_ids = set(escenario.recetas.values_list('id', flat=True))
        nombre_val = escenario.nombre
        descripcion_val = escenario.descripcion
        modalidad_val = escenario.modalidad
        consignas_val = escenario.consignas_personalizadas
        mostrar_consigna_val = escenario.mostrar_consigna_a_estudiantes
        activo_val = escenario.activo
        simular_quiebre_val = escenario.simular_quiebre
        medicamentos_quiebre_ids = escenario.obtener_ids_medicamentos_quiebre()
        medicamento_quiebre_id = medicamentos_quiebre_ids[0] if medicamentos_quiebre_ids else None
        simular_alerta_fefo_val = escenario.simular_alerta_fefo
        medicamentos_fefo_ids = escenario.obtener_ids_medicamentos_fefo()
        simular_consumo_carro_val = escenario.simular_consumo_carro
        carro_incidencia_id = escenario.obtener_carro_incidencia_id()
        carro_item_incidencia_id = escenario.obtener_item_carro_incidencia_id()
    else:
        selected_pacientes_ids = set()
        selected_recetas_ids = set()
        nombre_val = ''
        descripcion_val = ''
        modalidad_val = EscenarioSimulacion.Modalidad.LIBRE
        consignas_val = ''
        mostrar_consigna_val = True
        activo_val = False
        simular_quiebre_val = False
        medicamentos_quiebre_ids = []
        medicamento_quiebre_id = None
        simular_alerta_fefo_val = False
        medicamentos_fefo_ids = []
        simular_consumo_carro_val = False
        carro_incidencia_id = None
        carro_item_incidencia_id = None

    return {
        'escenario': escenario,
        'modo': 'editar' if escenario is not None else 'crear',
        'pacientes': pacientes,
        'recetas': recetas,
        'medicamentos_arsenal': medicamentos_arsenal,
        'medicos_habilitados': medicos_habilitados,
        'patologias_ges': patologias_ges,
        'carros_clinicos_activos': carros_clinicos_activos,
        'previsiones': Paciente.Prevision.choices,
        'tipos_receta': Receta.TipoReceta.choices,
        'modalidades': EscenarioSimulacion.Modalidad.choices,
        'selected_pacientes_ids': selected_pacientes_ids,
        'selected_recetas_ids': selected_recetas_ids,
        'nombre_val': nombre_val,
        'descripcion_val': descripcion_val,
        'modalidad_val': modalidad_val,
        'consignas_val': consignas_val,
        'mostrar_consigna_val': mostrar_consigna_val,
        'activo_val': activo_val,
        'simular_quiebre_val': simular_quiebre_val,
        'medicamento_quiebre_id': medicamento_quiebre_id,
        'medicamentos_quiebre_ids': medicamentos_quiebre_ids,
        'simular_alerta_fefo_val': simular_alerta_fefo_val,
        'medicamentos_fefo_ids': medicamentos_fefo_ids,
        'simular_consumo_carro_val': simular_consumo_carro_val,
        'carro_incidencia_id': carro_incidencia_id,
        'carro_item_incidencia_id': carro_item_incidencia_id,
    }


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para gestionar los Escenarios de Simulación.'
)
def escenario_list(request):
    """Listado de escenarios de simulación (evaluaciones / talleres docentes)."""
    from carros_clinicos.models import CarroClinico

    escenarios = list(
        EscenarioSimulacion.objects.select_related('creado_por', 'medicamento_quiebre')
        .annotate(
            total_pacientes=Count('pacientes', distinct=True),
            total_recetas=Count('recetas', distinct=True),
        )
        .order_by('-activo', '-fecha_creacion', 'nombre')
    )
    meds_mapa = {
        m.pk: m.nombre_generico
        for m in Medicamento.objects.filter(activo=True).only('id', 'nombre_generico')
    }
    carros_mapa = {
        c.pk: c.nombre
        for c in CarroClinico.objects.filter(activo=True).only('id', 'nombre')
    }
    for esc in escenarios:
        q_ids = esc.obtener_ids_medicamentos_quiebre()
        f_ids = esc.obtener_ids_medicamentos_fefo()
        c_id = esc.obtener_carro_incidencia_id()
        esc.resumen_quiebre_nombres = ', '.join(meds_mapa[i] for i in q_ids if i in meds_mapa)
        esc.resumen_fefo_nombres = ', '.join(meds_mapa[i] for i in f_ids if i in meds_mapa)
        esc.resumen_carro_nombre = carros_mapa.get(c_id, '') if c_id else ''

    medicamentos_activos = Medicamento.objects.filter(activo=True).order_by('nombre_generico')
    medicos_habilitados = MedicoPrescriptor.objects.filter(habilitado=True).order_by('apellido_paterno')
    return render(request, 'core/escenario_list.html', {
        'escenarios': escenarios,
        'medicamentos_activos': medicamentos_activos,
        'medicos_habilitados': medicos_habilitados,
        'previsiones': Paciente.Prevision.choices,
        'tipos_receta': Receta.TipoReceta.choices,
    })


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para crear Escenarios de Simulación.'
)
def escenario_crear(request):
    """Crear un nuevo escenario de simulación seleccionando modalidad, consignas, pacientes y recetas."""
    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        descripcion = request.POST.get('descripcion', '').strip()
        consignas_personalizadas = request.POST.get('consignas_personalizadas', '').strip()
        mostrar_consigna = request.POST.get('mostrar_consigna_a_estudiantes') == 'on'
        activar_al_guardar = request.POST.get('activo') == 'on'
        paciente_ids = [int(x) for x in request.POST.getlist('pacientes') if str(x).isdigit()]
        receta_ids = [int(x) for x in request.POST.getlist('recetas') if str(x).isdigit()]

        simular_quiebre_raw = request.POST.get('simular_quiebre') == 'on'
        simular_alerta_fefo_raw = request.POST.get('simular_alerta_fefo') == 'on'
        simular_consumo_carro_raw = request.POST.get('simular_consumo_carro') == 'on'

        modalidad_post = request.POST.get('modalidad', '').strip()
        if modalidad_post in (EscenarioSimulacion.Modalidad.LIBRE, EscenarioSimulacion.Modalidad.INCIDENCIAS):
            modalidad = modalidad_post
        elif simular_quiebre_raw or simular_alerta_fefo_raw or simular_consumo_carro_raw:
            modalidad = EscenarioSimulacion.Modalidad.INCIDENCIAS
        else:
            modalidad = EscenarioSimulacion.Modalidad.LIBRE

        es_incidencias = modalidad == EscenarioSimulacion.Modalidad.INCIDENCIAS
        (
            simular_quiebre,
            medicamento_quiebre,
            simular_alerta_fefo,
            simular_consumo_carro,
            config_incidencias,
        ) = _extraer_config_incidencias(request.POST, es_incidencias)

        if not nombre:
            messages.error(request, 'El nombre del escenario es obligatorio.')
            return render(request, 'core/escenario_form.html', _contexto_formulario_escenario(form_data=request.POST))

        if EscenarioSimulacion.objects.filter(nombre__iexact=nombre).exists():
            messages.error(request, f'Ya existe un escenario con el nombre "{nombre}". Elija un nombre único.')
            return render(request, 'core/escenario_form.html', _contexto_formulario_escenario(form_data=request.POST))

        if simular_quiebre and medicamento_quiebre is None:
            messages.error(request, 'Seleccione al menos un fármaco del arsenal para simular el quiebre de stock.')
            return render(request, 'core/escenario_form.html', _contexto_formulario_escenario(form_data=request.POST))

        incidencias_aplicadas = []
        with transaction.atomic():
            escenario = EscenarioSimulacion.objects.create(
                nombre=nombre,
                descripcion=descripcion,
                modalidad=modalidad,
                consignas_personalizadas=consignas_personalizadas,
                mostrar_consigna_a_estudiantes=mostrar_consigna,
                activo=False,
                creado_por=request.user,
                actualizado_en=timezone.now(),
                simular_quiebre=simular_quiebre,
                medicamento_quiebre=medicamento_quiebre,
                simular_alerta_fefo=simular_alerta_fefo,
                simular_consumo_carro=simular_consumo_carro,
                config_incidencias=config_incidencias,
            )
            escenario.pacientes.set(Paciente.objects.filter(id__in=paciente_ids))
            escenario.recetas.set(Receta.objects.filter(id__in=receta_ids))
            if activar_al_guardar:
                escenario.activar()
                incidencias_aplicadas = escenario.aplicar_incidencias(request.user)

            registrar_auditoria(
                request.user,
                'Creación de Escenario de Simulación',
                f'Escenario "{escenario.nombre}"',
                valores_nuevos={
                    'modalidad': escenario.modalidad,
                    'activo': escenario.activo,
                    'pacientes': escenario.pacientes.count(),
                    'recetas': escenario.recetas.count(),
                    'incidencias': incidencias_aplicadas,
                },
            )

        extra_inc = f' Incidencias aplicadas: {"; ".join(incidencias_aplicadas)}.' if incidencias_aplicadas else ''
        messages.success(request, f'Escenario "{escenario.nombre}" creado correctamente.{extra_inc}')
        return redirect('core:escenario_list')

    return render(request, 'core/escenario_form.html', _contexto_formulario_escenario())


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para editar Escenarios de Simulación.'
)
def escenario_editar(request, pk):
    """Editar nombre, descripción, modalidad, consignas, pacientes, recetas e incidencias de un escenario."""
    escenario = get_object_or_404(EscenarioSimulacion, pk=pk)

    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()
        descripcion = request.POST.get('descripcion', '').strip()
        consignas_personalizadas = request.POST.get('consignas_personalizadas', '').strip()
        mostrar_consigna = request.POST.get('mostrar_consigna_a_estudiantes') == 'on'
        activar_al_guardar = request.POST.get('activo') == 'on'
        paciente_ids = [int(x) for x in request.POST.getlist('pacientes') if str(x).isdigit()]
        receta_ids = [int(x) for x in request.POST.getlist('recetas') if str(x).isdigit()]

        simular_quiebre_raw = request.POST.get('simular_quiebre') == 'on'
        simular_alerta_fefo_raw = request.POST.get('simular_alerta_fefo') == 'on'
        simular_consumo_carro_raw = request.POST.get('simular_consumo_carro') == 'on'

        modalidad_post = request.POST.get('modalidad', '').strip()
        if modalidad_post in (EscenarioSimulacion.Modalidad.LIBRE, EscenarioSimulacion.Modalidad.INCIDENCIAS):
            modalidad = modalidad_post
        elif simular_quiebre_raw or simular_alerta_fefo_raw or simular_consumo_carro_raw:
            modalidad = EscenarioSimulacion.Modalidad.INCIDENCIAS
        else:
            modalidad = EscenarioSimulacion.Modalidad.LIBRE

        es_incidencias = modalidad == EscenarioSimulacion.Modalidad.INCIDENCIAS
        (
            simular_quiebre,
            medicamento_quiebre,
            simular_alerta_fefo,
            simular_consumo_carro,
            config_incidencias,
        ) = _extraer_config_incidencias(request.POST, es_incidencias)

        if not nombre:
            messages.error(request, 'El nombre del escenario es obligatorio.')
            return render(
                request,
                'core/escenario_form.html',
                _contexto_formulario_escenario(escenario=escenario, form_data=request.POST),
            )

        if EscenarioSimulacion.objects.exclude(pk=escenario.pk).filter(nombre__iexact=nombre).exists():
            messages.error(request, f'Ya existe otro escenario con el nombre "{nombre}".')
            return render(
                request,
                'core/escenario_form.html',
                _contexto_formulario_escenario(escenario=escenario, form_data=request.POST),
            )

        if simular_quiebre and medicamento_quiebre is None:
            messages.error(request, 'Seleccione al menos un fármaco del arsenal para simular el quiebre de stock.')
            return render(
                request,
                'core/escenario_form.html',
                _contexto_formulario_escenario(escenario=escenario, form_data=request.POST),
            )

        incidencias_aplicadas = []
        with transaction.atomic():
            era_activo = escenario.activo
            incidencias_prev = (
                escenario.modalidad,
                escenario.simular_quiebre,
                escenario.medicamento_quiebre_id,
                escenario.simular_alerta_fefo,
                escenario.simular_consumo_carro,
                escenario.config_incidencias or {},
            )
            incidencias_nuevas = (
                modalidad,
                simular_quiebre,
                medicamento_quiebre.pk if medicamento_quiebre else None,
                simular_alerta_fefo,
                simular_consumo_carro,
                config_incidencias,
            )
            incidencias_cambiaron = incidencias_prev != incidencias_nuevas

            estado_anterior = {
                'nombre': escenario.nombre,
                'modalidad': escenario.modalidad,
                'activo': era_activo,
                'pacientes': escenario.pacientes.count(),
                'recetas': escenario.recetas.count(),
            }
            escenario.nombre = nombre
            escenario.descripcion = descripcion
            escenario.modalidad = modalidad
            escenario.consignas_personalizadas = consignas_personalizadas
            escenario.mostrar_consigna_a_estudiantes = mostrar_consigna
            escenario.simular_quiebre = simular_quiebre
            escenario.medicamento_quiebre = medicamento_quiebre
            escenario.simular_alerta_fefo = simular_alerta_fefo
            escenario.simular_consumo_carro = simular_consumo_carro
            escenario.config_incidencias = config_incidencias
            escenario.actualizado_en = timezone.now()
            escenario.save(update_fields=[
                'nombre', 'descripcion', 'modalidad', 'consignas_personalizadas',
                'mostrar_consigna_a_estudiantes', 'simular_quiebre', 'medicamento_quiebre',
                'simular_alerta_fefo', 'simular_consumo_carro', 'config_incidencias', 'actualizado_en'
            ])
            escenario.pacientes.set(Paciente.objects.filter(id__in=paciente_ids))
            escenario.recetas.set(Receta.objects.filter(id__in=receta_ids))

            if activar_al_guardar:
                escenario.activar()
                if (not era_activo) or incidencias_cambiaron:
                    incidencias_aplicadas = escenario.aplicar_incidencias(request.user)
            elif era_activo and not activar_al_guardar:
                escenario.activo = False
                escenario.actualizado_en = timezone.now()
                escenario.save(update_fields=['activo', 'actualizado_en'])

            registrar_auditoria(
                request.user,
                'Edición de Escenario de Simulación',
                f'Escenario "{escenario.nombre}"',
                valores_anteriores=estado_anterior,
                valores_nuevos={
                    'nombre': escenario.nombre,
                    'modalidad': escenario.modalidad,
                    'activo': escenario.activo,
                    'pacientes': escenario.pacientes.count(),
                    'recetas': escenario.recetas.count(),
                    'incidencias': incidencias_aplicadas,
                },
            )

        extra_inc = f' Incidencias aplicadas: {"; ".join(incidencias_aplicadas)}.' if incidencias_aplicadas else ''
        messages.success(request, f'Escenario "{escenario.nombre}" actualizado correctamente.{extra_inc}')
        return redirect('core:escenario_list')

    return render(request, 'core/escenario_form.html', _contexto_formulario_escenario(escenario=escenario))


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para activar Escenarios de Simulación.'
)
def escenario_activar(request, pk):
    """Activa un escenario desactivando atómicamente el anterior y aplica sus incidencias."""
    if request.method != 'POST':
        return redirect('core:escenario_list')

    escenario = get_object_or_404(EscenarioSimulacion, pk=pk)
    with transaction.atomic():
        anterior = EscenarioSimulacion.obtener_activo()
        anterior_nombre = anterior.nombre if anterior else 'Ninguno'
        escenario.activar()
        incidencias_aplicadas = escenario.aplicar_incidencias(request.user)
        registrar_auditoria(
            request.user,
            'Activación de Escenario de Simulación',
            f'Escenario "{escenario.nombre}"',
            valores_anteriores={'escenario_activo': anterior_nombre},
            valores_nuevos={
                'escenario_activo': escenario.nombre,
                'incidencias_aplicadas': incidencias_aplicadas,
            },
        )

    extra_inc = f' Incidencias aplicadas: {"; ".join(incidencias_aplicadas)}.' if incidencias_aplicadas else ''
    messages.success(request, f'Escenario "{escenario.nombre}" activado para los estudiantes.{extra_inc}')
    return redirect('core:escenario_list')


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para restaurar recetas de un Escenario de Simulación.'
)
def escenario_restaurar_recetas(request, pk):
    """
    Devuelve todas las recetas vinculadas a un escenario a estado Pendiente
    (cantidad_dispensada=0 en sus ítems) sin modificar inventario, lotes ni carros clínicos.
    """
    if request.method != 'POST':
        return redirect('core:escenario_list')

    from dispensacion.models import DetalleReceta
    from ges.models import CuotaGES

    escenario = get_object_or_404(EscenarioSimulacion, pk=pk)
    with transaction.atomic():
        receta_ids = list(escenario.recetas.values_list('id', flat=True))
        CuotaGES.objects.filter(dispensacion__receta_id__in=receta_ids).delete()
        DetalleReceta.objects.filter(receta_id__in=receta_ids).update(cantidad_dispensada=0)
        total_restauradas = Receta.objects.filter(id__in=receta_ids).update(
            estado=Receta.EstadoReceta.PENDIENTE,
            autorizada_qf=False,
            qf_autorizador=None,
            fecha_autorizacion_qf=None,
            firma_qf='',
        )
        escenario.marcar_actualizado()
        registrar_auditoria(
            request.user,
            'Restauración de Recetas de Escenario',
            f'Escenario "{escenario.nombre}" ({total_restauradas} recetas)',
            valores_nuevos={'recetas_restauradas': total_restauradas, 'estado': 'pendiente', 'dispensado': 0},
        )

    messages.success(
        request,
        f'Se restauraron {total_restauradas} receta(s) del escenario "{escenario.nombre}" a estado Pendiente (dispensado = 0). El inventario, lotes y carros clínicos no fueron alterados.'
    )
    return redirect('core:escenario_list')


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para reiniciar por completo un Escenario de Simulación.'
)
def escenario_reiniciar_completo(request, pk):
    """
    Reinicia por completo un escenario de simulación a su punto de partida:
    - Revierte entregas, cuotas GES, asientos de controlados y stock consumido de las recetas del escenario.
    - Restaura todas las recetas del escenario a Pendiente (renovando vigencia de recetas normales y preservando casos vencidos).
    - Si tiene incidencias automáticas: anula borradores CENABAST abiertos de quiebre y reaplica quiebre de stock,
      lotes FEFO/vencido en vitrina (sacándolos de cuarentena) y consumo/apertura de precinto en Carro Clínico.
    - Reactiva y regenera como no leídas todas las alertas de la campana (AlertaSistema).
    - Mantiene intactos usuarios, contraseñas, otros escenarios y el banco general de pacientes.
    """
    if request.method != 'POST':
        return redirect('core:escenario_list')

    from controlados.models import LibroControlados
    from dispensacion.models import DetalleDispensacion, DetalleReceta
    from farmacia.models import OrdenAbastecimiento
    from ges.models import CuotaGES

    escenario = get_object_or_404(EscenarioSimulacion, pk=pk)
    hoy = timezone.localdate()

    with transaction.atomic():
        recetas_esc = list(escenario.recetas.all())
        receta_ids = [r.pk for r in recetas_esc]

        # 1. Revertir cuotas GES, asientos de controlados de esas recetas y devolver stock físico consumido (agregado por lote)
        CuotaGES.objects.filter(dispensacion__receta_id__in=receta_ids).delete()
        with LibroControlados.permitir_reinicio_docente():
            LibroControlados.objects.filter(receta_id__in=receta_ids).delete()

        devoluciones_por_lote = {}
        for lid, cant in DetalleDispensacion.objects.filter(
            dispensacion__receta_id__in=receta_ids
        ).values_list('lote_id', 'cantidad'):
            if lid and cant and cant > 0:
                devoluciones_por_lote[lid] = devoluciones_por_lote.get(lid, 0) + cant

        stock_devuelto = 0
        if devoluciones_por_lote:
            from farmacia.models import Lote
            for lote_obj in Lote.objects.select_for_update().filter(pk__in=devoluciones_por_lote.keys()):
                if lote_obj.activo and not lote_obj.en_cuarentena:
                    cant_dev = devoluciones_por_lote[lote_obj.pk]
                    lote_obj.cantidad_actual += cant_dev
                    lote_obj.save(update_fields=['cantidad_actual'])
                    stock_devuelto += cant_dev

        DetalleDispensacion.objects.filter(dispensacion__receta_id__in=receta_ids).delete()
        dispensaciones_eliminadas, _ = Dispensacion.objects.filter(receta_id__in=receta_ids).delete()
        DetalleReceta.objects.filter(receta_id__in=receta_ids).update(cantidad_dispensada=0)

        # 2. Restaurar recetas a Pendiente y mantener vigentes las normales (respetando recetas trampa vencidas)
        for rec in recetas_esc:
            texto_rec = f'{rec.diagnostico} {rec.observaciones}'.lower()
            es_caso_vencido = (
                rec.numero_receta == 'REC-DEMO-004'
                or 'vencida' in texto_rec
                or 'fuera de vigencia' in texto_rec
                or 'caso trampa' in texto_rec
            )
            rec.estado = Receta.EstadoReceta.PENDIENTE
            rec.autorizada_qf = False
            rec.qf_autorizador = None
            rec.fecha_autorizacion_qf = None
            rec.firma_qf = ''
            if es_caso_vencido:
                rec.fecha_emision = hoy - timedelta(days=40)
                rec.fecha_vencimiento = hoy - timedelta(days=10)
            elif rec.fecha_vencimiento <= hoy:
                dias_vig = 30 if rec.tipo in (
                    Receta.TipoReceta.CRONICA,
                    Receta.TipoReceta.RETENIDA,
                    Receta.TipoReceta.CHEQUE,
                ) else 15
                rec.fecha_emision = hoy
                rec.fecha_vencimiento = hoy + timedelta(days=dias_vig)
            rec.save(update_fields=[
                'estado', 'autorizada_qf', 'qf_autorizador',
                'fecha_autorizacion_qf', 'firma_qf',
                'fecha_emision', 'fecha_vencimiento',
            ])

        # 3. Limpiar alertas previas del escenario; solo reactivar alertas globales e incidencias si este escenario está activo
        AlertaSistema.objects.filter(mensaje__icontains=escenario.nombre).delete()
        if escenario.activo:
            AlertaSistema.objects.filter(leida=True).update(leida=False)

        # 4. Si el escenario activo simula quiebre, anular borradores CENABAST abiertos de esos fármacos para permitir nueva propuesta
        ordenes_anuladas = 0
        if escenario.activo and escenario.modalidad == EscenarioSimulacion.Modalidad.INCIDENCIAS and escenario.simular_quiebre:
            quiebre_ids = {m.pk for m in escenario.obtener_medicamentos_quiebre()}
            if quiebre_ids:
                ordenes_abiertas = OrdenAbastecimiento.objects.filter(
                    estado__in=[
                        OrdenAbastecimiento.EstadoOrden.PENDIENTE,
                        OrdenAbastecimiento.EstadoOrden.ENVIADA,
                    ]
                ).prefetch_related('detalles')
                for ord_ab in ordenes_abiertas:
                    ids_ord = set(ord_ab.detalles.values_list('medicamento_id', flat=True))
                    if ids_ord and ids_ord.issubset(quiebre_ids):
                        ord_ab.estado = OrdenAbastecimiento.EstadoOrden.ANULADA
                        ord_ab.save(update_fields=['estado'])
                        ordenes_anuladas += 1

        # 5. Reaplicar incidencias configuradas solo si el escenario está activo (evita alterar stock del escenario en curso)
        incidencias_aplicadas = escenario.aplicar_incidencias(request.user) if escenario.activo else []
        escenario.marcar_actualizado()

        total_alertas_activas = AlertaSistema.objects.filter(leida=False).count()
        registrar_auditoria(
            request.user,
            'Reinicio Completo de Escenario de Simulación',
            f'Escenario "{escenario.nombre}"',
            valores_nuevos={
                'recetas_restauradas': len(recetas_esc),
                'dispensaciones_revertidas': dispensaciones_eliminadas,
                'unidades_devueltas_stock': stock_devuelto,
                'ordenes_borrador_anuladas': ordenes_anuladas,
                'incidencias_reaplicadas': incidencias_aplicadas,
                'alertas_no_leidas_activas': total_alertas_activas,
            },
        )

    partes_resumen = [
        f'{len(recetas_esc)} receta(s) en Pendiente',
        f'{total_alertas_activas} alerta(s) activa(s) en campana',
    ]
    if incidencias_aplicadas:
        partes_resumen.append(f'{len(incidencias_aplicadas)} incidencia(s) restaurada(s)')
    messages.success(
        request,
        f'Escenario "{escenario.nombre}" reiniciado al estado inicial ({", ".join(partes_resumen)}).'
    )
    return redirect('core:escenario_list')


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para duplicar Escenarios de Simulación.'
)
def escenario_duplicar(request, pk):
    """Duplica un escenario existente (copiando configuración, pacientes y recetas) como borrador inactivo."""
    if request.method != 'POST':
        return redirect('core:escenario_list')

    origen = get_object_or_404(EscenarioSimulacion, pk=pk)
    base_nombre = f'{origen.nombre} (Copia)'
    nombre_nuevo = base_nombre
    sufijo = 2
    while EscenarioSimulacion.objects.filter(nombre__iexact=nombre_nuevo).exists():
        nombre_nuevo = f'{origen.nombre} (Copia {sufijo})'
        sufijo += 1

    with transaction.atomic():
        copia = EscenarioSimulacion.objects.create(
            nombre=nombre_nuevo[:150],
            descripcion=origen.descripcion,
            modalidad=origen.modalidad,
            consignas_personalizadas=origen.consignas_personalizadas,
            mostrar_consigna_a_estudiantes=origen.mostrar_consigna_a_estudiantes,
            activo=False,
            creado_por=request.user,
            actualizado_en=timezone.now(),
            simular_quiebre=origen.simular_quiebre,
            medicamento_quiebre=origen.medicamento_quiebre,
            simular_alerta_fefo=origen.simular_alerta_fefo,
            simular_consumo_carro=origen.simular_consumo_carro,
            config_incidencias=dict(origen.config_incidencias or {}),
        )
        copia.pacientes.set(origen.pacientes.all())
        copia.recetas.set(origen.recetas.all())
        registrar_auditoria(
            request.user,
            'Duplicación de Escenario de Simulación',
            f'"{origen.nombre}" -> "{copia.nombre}"',
            valores_nuevos={
                'escenario_origen': origen.nombre,
                'escenario_copia': copia.nombre,
                'pacientes': copia.pacientes.count(),
                'recetas': copia.recetas.count(),
            },
        )

    messages.success(
        request,
        f'Escenario duplicado como "{copia.nombre}". Puede editarlo o activarlo cuando lo necesite.'
    )
    return redirect('core:escenario_list')


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para inyectar casos rápidos en un Escenario de Simulación.'
)
def escenario_inyectar_caso(request, pk):
    """
    Inyecta en vivo un paciente nuevo + receta pendiente dentro de un escenario
    y actualiza su timestamp para que las sesiones abiertas se sincronicen solas.
    """
    if request.method != 'POST':
        return redirect('core:escenario_list')

    from dispensacion.models import DetalleReceta

    escenario = get_object_or_404(EscenarioSimulacion, pk=pk)
    nombres = request.POST.get('nombres', '').strip() or 'Valentina Sofía'
    apellido_paterno = request.POST.get('apellido_paterno', '').strip() or 'Riquelme'
    apellido_materno = request.POST.get('apellido_materno', '').strip() or 'Navarro'
    rut_raw = request.POST.get('rut', '').strip()
    prevision = request.POST.get('prevision', Paciente.Prevision.FONASA_B).strip()
    previsiones_validas = {c[0] for c in Paciente.Prevision.choices}
    if prevision not in previsiones_validas:
        prevision = Paciente.Prevision.FONASA_B

    if rut_raw:
        if not validar_rut(rut_raw):
            messages.error(request, 'El RUT ingresado para el caso rápido no es válido (Módulo 11).')
            return redirect('core:escenario_list')
        rut_fmt = formatear_rut(rut_raw)
        if Paciente.objects.filter(rut=rut_fmt).exists():
            messages.error(request, f'Ya existe un paciente registrado con el RUT {rut_fmt}. Deja el campo vacío para generar uno automático.')
            return redirect('core:escenario_list')
    else:
        rut_fmt = generar_rut_unico_paciente()

    med_id = request.POST.get('medicamento_id', '').strip()
    medicamento = (
        Medicamento.objects.filter(pk=int(med_id), activo=True).first()
        if med_id.isdigit()
        else Medicamento.objects.filter(activo=True).order_by('id').first()
    )
    if medicamento is None:
        messages.error(request, 'No hay medicamentos activos disponibles en el arsenal para inyectar la receta.')
        return redirect('core:escenario_list')

    medico_id = request.POST.get('medico_id', '').strip()
    medico = (
        MedicoPrescriptor.objects.filter(pk=int(medico_id), habilitado=True).first()
        if medico_id.isdigit()
        else MedicoPrescriptor.objects.filter(habilitado=True).first()
    )
    if medico is None:
        messages.error(request, 'No hay médicos prescriptores habilitados registrados.')
        return redirect('core:escenario_list')

    try:
        cantidad = max(1, int(request.POST.get('cantidad', '30') or 30))
    except ValueError:
        cantidad = 30

    tipo = request.POST.get('tipo', Receta.TipoReceta.SIMPLE).strip()
    if tipo not in {c[0] for c in Receta.TipoReceta.choices}:
        tipo = Receta.TipoReceta.SIMPLE
    if medicamento.es_estupefaciente:
        tipo = Receta.TipoReceta.CHEQUE
    elif medicamento.es_controlado and tipo not in (Receta.TipoReceta.RETENIDA, Receta.TipoReceta.CHEQUE):
        tipo = Receta.TipoReceta.RETENIDA
    elif not medicamento.es_controlado and tipo in (Receta.TipoReceta.RETENIDA, Receta.TipoReceta.CHEQUE):
        tipo = Receta.TipoReceta.SIMPLE

    diagnostico = request.POST.get('diagnostico', '').strip() or 'Consulta morbilidad aguda / control en vivo'
    posologia = request.POST.get('posologia', '').strip() or '1 unidad cada 12 horas según indicación médica'
    cronico = request.POST.get('cronico') == 'on'

    hoy = date.today()
    dias_vigencia = 90 if tipo == Receta.TipoReceta.CRONICA else 30

    with transaction.atomic():
        paciente = Paciente.objects.create(
            rut=rut_fmt,
            nombres=nombres,
            apellido_paterno=apellido_paterno,
            apellido_materno=apellido_materno,
            fecha_nacimiento=date(1978, 6, 15),
            sexo='F',
            prevision=prevision,
            cronico=cronico,
        )

        correlativo = Receta.objects.count() + 1
        while Receta.objects.filter(numero_receta=f'REC-LIVE-{correlativo:04d}').exists():
            correlativo += 1
        num_receta = f'REC-LIVE-{correlativo:04d}'

        receta = Receta.objects.create(
            numero_receta=num_receta,
            paciente=paciente,
            medico=medico,
            tipo=tipo,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico=diagnostico,
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=dias_vigencia),
            observaciones=f'Caso inyectado en vivo por docente en escenario "{escenario.nombre}".',
            autorizada_qf=False,
        )
        DetalleReceta.objects.create(
            receta=receta,
            medicamento=medicamento,
            cantidad_prescrita=cantidad,
            posologia=posologia,
            dias_tratamiento=30,
        )

        escenario.pacientes.add(paciente)
        escenario.recetas.add(receta)
        escenario.marcar_actualizado()

        registrar_auditoria(
            request.user,
            'Inyección de Caso Rápido en Escenario',
            f'Escenario "{escenario.nombre}" -> {paciente.nombre_completo} ({receta.numero_receta})',
            valores_nuevos={
                'paciente_rut': paciente.rut,
                'receta': receta.numero_receta,
                'medicamento': medicamento.nombre_generico,
                'cantidad': cantidad,
            },
        )

    messages.success(
        request,
        f'Caso rápido inyectado en "{escenario.nombre}": {paciente.nombre_completo} ({paciente.rut}) con receta {receta.numero_receta} ({medicamento.nombre_generico} x{cantidad}). Se reflejará automáticamente en las pantallas abiertas.'
    )
    return redirect('core:escenario_list')


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para eliminar Escenarios de Simulación.'
)
def escenario_eliminar(request, pk):
    """
    Elimina únicamente la agrupación del escenario (conservando pacientes y recetas en DB).
    Bloquea la eliminación si el escenario se encuentra actualmente activo.
    """
    if request.method != 'POST':
        return redirect('core:escenario_list')

    escenario = get_object_or_404(EscenarioSimulacion, pk=pk)
    if escenario.activo:
        messages.error(request, 'Activa otro escenario antes de eliminar este.')
        return redirect('core:escenario_list')

    nombre = escenario.nombre
    n_pac = escenario.pacientes.count()
    n_rec = escenario.recetas.count()
    escenario.delete()

    registrar_auditoria(
        request.user,
        'Eliminación de Escenario de Simulación',
        f'Escenario "{nombre}"',
        valores_anteriores={'nombre': nombre, 'pacientes_agrupados': n_pac, 'recetas_agrupadas': n_rec},
        valores_nuevos={'pacientes_y_recetas_conservados': True},
    )
    messages.success(
        request,
        f'Escenario "{nombre}" eliminado correctamente. Los pacientes y recetas asociados permanecen intactos en el sistema.'
    )
    return redirect('core:escenario_list')


def _parse_ajax_payload(request):
    """Acepta tanto JSON (application/json) como form-urlencoded/multipart."""
    content_type = request.META.get('CONTENT_TYPE', '') or ''
    if 'application/json' in content_type:
        try:
            return json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, UnicodeDecodeError):
            return {}
    return request.POST


def _serializar_paciente_escenario(paciente):
    """Serializa un Paciente para insertarlo dinámicamente en el constructor de escenarios."""
    from ges.models import InscripcionGES
    ges_activas = list(
        InscripcionGES.objects.filter(paciente=paciente, activa=True)
        .select_related('patologia')
        .values('patologia__codigo', 'patologia__nombre')
    )
    ges_list = [{'codigo': g['patologia__codigo'], 'nombre': g['patologia__nombre']} for g in ges_activas]
    ges_search = ' '.join(f"{g['codigo']} {g['nombre']}" for g in ges_list)
    search_text = (
        f"{paciente.nombre_completo} {paciente.rut} {paciente.get_prevision_display()} "
        f"{'cronico' if paciente.cronico else ''} {ges_search}"
    ).lower()
    return {
        'id': paciente.pk,
        'rut': paciente.rut,
        'nombre_completo': paciente.nombre_completo,
        'prevision_display': paciente.get_prevision_display(),
        'cronico': paciente.cronico,
        'patologias_ges': ges_list,
        'search_text': search_text,
    }


def _serializar_receta_escenario(receta):
    """Serializa una Receta para insertarla dinámicamente en el constructor de escenarios."""
    detalles = list(receta.detalles.select_related('medicamento').all())
    detalles_resumen = ', '.join(
        f'{d.medicamento.nombre_generico} ({d.cantidad_prescrita})' for d in detalles
    ) or 'Sin ítems prescritos'
    es_vencida = receta.esta_vencida
    estado_badge = 'Vencida' if es_vencida else receta.get_estado_display()
    search_text = (
        f"{receta.numero_receta} {receta.paciente.nombre_completo} {receta.paciente.rut} "
        f"{receta.get_tipo_display()} {estado_badge} {detalles_resumen}"
    ).lower()
    return {
        'id': receta.pk,
        'numero_receta': receta.numero_receta,
        'paciente_id': receta.paciente_id,
        'paciente_nombre': receta.paciente.nombre_completo,
        'paciente_rut': receta.paciente.rut,
        'tipo_display': receta.get_tipo_display(),
        'estado': receta.estado,
        'estado_display': estado_badge,
        'esta_vencida': es_vencida,
        'detalles_resumen': detalles_resumen,
        'search_text': search_text,
    }


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede crear pacientes inline desde el constructor de escenarios.'
)
def api_escenario_crear_paciente(request):
    """
    Endpoint JSON AJAX para crear un Paciente desde el modal del constructor de escenarios
    sin recargar la página y sin vincularlo automáticamente a otros escenarios.
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    from ges.models import PatologiaGES, InscripcionGES

    data = _parse_ajax_payload(request)
    rut = str(data.get('rut', '') or '').strip()
    nombres = str(data.get('nombres', '') or '').strip()
    apellido_paterno = str(data.get('apellido_paterno', '') or '').strip()
    apellido_materno = str(data.get('apellido_materno', '') or '').strip()
    fecha_nacimiento = str(data.get('fecha_nacimiento', '') or '').strip()
    sexo = str(data.get('sexo', 'F') or 'F').strip()
    prevision = str(data.get('prevision', Paciente.Prevision.FONASA_A) or Paciente.Prevision.FONASA_A).strip()
    cronico_raw = data.get('cronico', False)
    cronico = cronico_raw in (True, 'true', 'True', 'on', '1', 1)
    patologia_ges_id = str(data.get('patologia_ges_id', '') or '').strip()

    tercero_nombre = str(data.get('tercero_autorizado_nombre', '') or '').strip()
    tercero_rut_raw = str(data.get('tercero_autorizado_rut', '') or '').strip()
    tercero_parentesco = str(data.get('tercero_autorizado_parentesco', '') or '').strip()

    if not all([rut, nombres, apellido_paterno, apellido_materno, fecha_nacimiento]):
        return JsonResponse(
            {'ok': False, 'error': 'Completa todos los campos obligatorios (RUT, nombres, apellidos y fecha de nacimiento).'},
            status=400,
        )

    if not validar_rut(rut):
        return JsonResponse(
            {'ok': False, 'error': 'El RUT ingresado no es válido (verifique formato y dígito verificador Módulo 11).'},
            status=400,
        )

    rut_fmt = formatear_rut(rut)
    if Paciente.objects.filter(rut=rut_fmt).exists():
        return JsonResponse(
            {'ok': False, 'error': f'Ya existe un paciente registrado con el RUT {rut_fmt}.'},
            status=400,
        )

    previsiones_validas = {c[0] for c in Paciente.Prevision.choices}
    if prevision not in previsiones_validas:
        return JsonResponse(
            {'ok': False, 'error': 'La previsión debe pertenecer a la red pública (FONASA A-D, PRAIS o Sin Previsión).'},
            status=400,
        )

    if sexo not in ('M', 'F', 'I'):
        sexo = 'F'

    try:
        fecha_nac_val = date.fromisoformat(fecha_nacimiento)
    except ValueError:
        return JsonResponse(
            {'ok': False, 'error': 'La fecha de nacimiento ingresada no tiene un formato válido (YYYY-MM-DD).'},
            status=400,
        )
    if fecha_nac_val > date.today():
        return JsonResponse(
            {'ok': False, 'error': 'La fecha de nacimiento no puede ser futura.'},
            status=400,
        )

    tercero_rut_fmt = ''
    if tercero_rut_raw:
        if not validar_rut(tercero_rut_raw):
            return JsonResponse(
                {'ok': False, 'error': 'El RUT del tercero autorizado no es válido (Módulo 11).'},
                status=400,
            )
        tercero_rut_fmt = formatear_rut(tercero_rut_raw)

    try:
        with transaction.atomic():
            paciente = Paciente.objects.create(
                rut=rut_fmt,
                nombres=nombres,
                apellido_paterno=apellido_paterno,
                apellido_materno=apellido_materno,
                fecha_nacimiento=fecha_nac_val,
                sexo=sexo,
                prevision=prevision,
                cronico=cronico,
                tercero_autorizado_nombre=tercero_nombre,
                tercero_autorizado_rut=tercero_rut_fmt,
                tercero_autorizado_parentesco=tercero_parentesco,
            )

            if patologia_ges_id.isdigit():
                pat = PatologiaGES.objects.filter(pk=int(patologia_ges_id), activa=True).first()
                if pat:
                    hoy = date.today()
                    InscripcionGES.objects.get_or_create(
                        paciente=paciente,
                        patologia=pat,
                        defaults={
                            'fecha_inscripcion': hoy,
                            'fecha_inicio_periodo': hoy,
                            'fecha_fin_periodo': hoy + timedelta(days=365),
                            'activa': True,
                        },
                    )

            registrar_auditoria(
                request.user,
                'Creación Rápida de Paciente (Constructor de Escenario)',
                f'Paciente {paciente.rut} ({paciente.nombre_completo})',
                valores_nuevos={'rut': paciente.rut, 'prevision': paciente.prevision, 'cronico': paciente.cronico},
            )
    except Exception:
        logger.exception('Error inesperado en api_escenario_crear_paciente')
        return JsonResponse({'ok': False, 'error': 'No fue posible crear el paciente. Verifique los datos ingresados.'}, status=400)

    return JsonResponse({'ok': True, 'paciente': _serializar_paciente_escenario(paciente)}, status=201)


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede crear recetas inline desde el constructor de escenarios.'
)
def api_escenario_crear_receta(request):
    """
    Endpoint JSON AJAX para crear una Receta (+ DetalleReceta) desde el modal
    del constructor de escenarios sin recargar la página ni alterar otros escenarios.
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    from dispensacion.models import DetalleReceta

    data = _parse_ajax_payload(request)
    paciente_id = str(data.get('paciente_id', '') or '').strip()
    medico_id = str(data.get('medico_id', '') or '').strip()
    medicamento_id = str(data.get('medicamento_id', '') or '').strip()
    tipo = str(data.get('tipo', Receta.TipoReceta.SIMPLE) or Receta.TipoReceta.SIMPLE).strip()
    diagnostico = str(data.get('diagnostico', '') or '').strip()
    posologia = str(data.get('posologia', '') or '').strip() or 'Según indicación médica'
    simular_vencida_raw = data.get('simular_vencida', False)
    simular_vencida = simular_vencida_raw in (True, 'true', 'True', 'on', '1', 1)

    try:
        cantidad = int(data.get('cantidad', 0) or 0)
    except (TypeError, ValueError):
        cantidad = 0

    if not paciente_id.isdigit() or not medico_id.isdigit() or not medicamento_id.isdigit():
        return JsonResponse({'ok': False, 'error': 'Selecciona paciente, médico prescriptor y medicamento.'}, status=400)
    if cantidad <= 0:
        return JsonResponse({'ok': False, 'error': 'La cantidad prescrita debe ser mayor a 0.'}, status=400)
    if not diagnostico:
        return JsonResponse({'ok': False, 'error': 'Ingresa un diagnóstico clínico para la receta.'}, status=400)

    paciente = Paciente.objects.filter(pk=int(paciente_id), activo=True).first()
    medico = MedicoPrescriptor.objects.filter(pk=int(medico_id), habilitado=True).first()
    medicamento = Medicamento.objects.filter(pk=int(medicamento_id), activo=True).first()
    if not paciente or not medico or not medicamento:
        return JsonResponse({'ok': False, 'error': 'Paciente, médico o medicamento no encontrado o inactivo.'}, status=400)

    tipos_validos = {c[0] for c in Receta.TipoReceta.choices}
    if tipo not in tipos_validos:
        tipo = Receta.TipoReceta.SIMPLE

    if medicamento.es_estupefaciente:
        tipo = Receta.TipoReceta.CHEQUE
    elif medicamento.es_controlado and tipo not in (Receta.TipoReceta.RETENIDA, Receta.TipoReceta.CHEQUE):
        tipo = Receta.TipoReceta.RETENIDA
    elif not medicamento.es_controlado and tipo in (Receta.TipoReceta.RETENIDA, Receta.TipoReceta.CHEQUE):
        tipo = Receta.TipoReceta.SIMPLE

    hoy = date.today()
    if simular_vencida:
        f_emision = hoy - timedelta(days=45)
        f_venc = hoy - timedelta(days=15)
    else:
        f_emision = hoy
        dias_vig = 90 if tipo == Receta.TipoReceta.CRONICA else 30
        f_venc = hoy + timedelta(days=dias_vig)

    try:
        with transaction.atomic():
            correlativo = Receta.objects.count() + 1
            while Receta.objects.filter(numero_receta=f'REC-ESC-{correlativo:04d}').exists():
                correlativo += 1
            num_receta = f'REC-ESC-{correlativo:04d}'

            receta = Receta.objects.create(
                numero_receta=num_receta,
                paciente=paciente,
                medico=medico,
                tipo=tipo,
                estado=Receta.EstadoReceta.PENDIENTE,
                diagnostico=diagnostico,
                fecha_emision=f_emision,
                fecha_vencimiento=f_venc,
                observaciones='Receta creada desde Constructor de Escenarios de Simulación.',
                autorizada_qf=False,
            )
            DetalleReceta.objects.create(
                receta=receta,
                medicamento=medicamento,
                cantidad_prescrita=cantidad,
                posologia=posologia,
                dias_tratamiento=30,
            )
            registrar_auditoria(
                request.user,
                'Creación Rápida de Receta (Constructor de Escenario)',
                f'Receta {receta.numero_receta} ({paciente.rut})',
                valores_nuevos={
                    'tipo': tipo,
                    'medicamento': medicamento.nombre_generico,
                    'cantidad': cantidad,
                    'simular_vencida': simular_vencida,
                },
            )
    except Exception:
        logger.exception('Error inesperado en api_escenario_crear_receta')
        return JsonResponse({'ok': False, 'error': 'No fue posible crear la receta. Verifique los datos ingresados.'}, status=400)

    return JsonResponse({'ok': True, 'receta': _serializar_receta_escenario(receta)}, status=201)


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) puede generar casos aleatorios en el constructor de escenarios.'
)
def api_escenario_caso_aleatorio(request):
    """
    Genera vía AJAX un paciente ficticio nuevo (RUT chileno válido único) junto con
    una receta realista pendiente, sin vincularlos a Escenario Base ni a otros escenarios.
    """
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    import random
    from dispensacion.models import DetalleReceta

    medico = MedicoPrescriptor.objects.filter(habilitado=True).order_by('?').first()
    medicamento = Medicamento.objects.filter(activo=True).order_by('?').first()
    if not medico or not medicamento:
        return JsonResponse(
            {'ok': False, 'error': 'Debe existir al menos un médico habilitado y un medicamento activo en el arsenal.'},
            status=400,
        )

    nombres_pool = [
        ('Camila Fernanda', 'F'), ('Sebastián Andrés', 'M'), ('Constanza Belén', 'F'),
        ('Diego Alejandro', 'M'), ('Javiera Antonia', 'F'), ('Cristóbal Ignacio', 'M'),
        ('Francisca Paz', 'F'), ('Felipe Eduardo', 'M'), ('Martina Isidora', 'F'),
        ('Nicolás Patricio', 'M'),
    ]
    apellidos_pool = [
        'Rojas', 'Muñoz', 'Díaz', 'Contreras', 'Sepúlveda', 'Fuentes',
        'Araya', 'Espinoza', 'Valdés', 'Pizarro', 'Cárdenas', 'Navarro',
    ]
    nombre_elegido, sexo_elegido = random.choice(nombres_pool)
    ap_pat = random.choice(apellidos_pool)
    ap_mat = random.choice([a for a in apellidos_pool if a != ap_pat])
    prevision = random.choice([
        Paciente.Prevision.FONASA_A,
        Paciente.Prevision.FONASA_B,
        Paciente.Prevision.FONASA_C,
        Paciente.Prevision.FONASA_D,
        Paciente.Prevision.PRAIS,
    ])
    cronico = random.choice([True, False])
    anio_nac = random.randint(1950, 1998)
    mes_nac = random.randint(1, 12)
    dia_nac = random.randint(1, 28)

    if medicamento.es_estupefaciente:
        tipo_rec = Receta.TipoReceta.CHEQUE
        diagnostico = 'Manejo del dolor severo / estupefaciente controlado D.S. 404'
        cantidad = 10
        posologia = 'Según indicación médica estricta (Receta Cheque)'
        dias_vig = 30
    elif medicamento.es_controlado:
        tipo_rec = Receta.TipoReceta.RETENIDA
        diagnostico = 'Trastorno de ansiedad / manejo controlado D.S. 405'
        cantidad = 30
        posologia = '1 comprimido en la noche según indicación médica'
        dias_vig = 30
    elif cronico:
        tipo_rec = Receta.TipoReceta.CRONICA
        diagnostico = 'Control de patología crónica compensada (PSCV)'
        cantidad = 30
        posologia = '1 unidad cada 24 horas en forma continua'
        dias_vig = 90
    else:
        tipo_rec = Receta.TipoReceta.SIMPLE
        diagnostico = 'Consulta de morbilidad aguda APS'
        cantidad = 20
        posologia = '1 unidad cada 12 horas por 10 días'
        dias_vig = 30

    hoy = date.today()
    with transaction.atomic():
        rut_unico = generar_rut_unico_paciente()
        paciente = Paciente.objects.create(
            rut=rut_unico,
            nombres=nombre_elegido,
            apellido_paterno=ap_pat,
            apellido_materno=ap_mat,
            fecha_nacimiento=date(anio_nac, mes_nac, dia_nac),
            sexo=sexo_elegido,
            prevision=prevision,
            cronico=cronico,
        )

        correlativo = Receta.objects.count() + 1
        while Receta.objects.filter(numero_receta=f'REC-RND-{correlativo:04d}').exists():
            correlativo += 1
        num_receta = f'REC-RND-{correlativo:04d}'

        receta = Receta.objects.create(
            numero_receta=num_receta,
            paciente=paciente,
            medico=medico,
            tipo=tipo_rec,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico=diagnostico,
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=dias_vig),
            observaciones='Caso aleatorio generado desde Constructor de Escenarios.',
            autorizada_qf=False,
        )
        DetalleReceta.objects.create(
            receta=receta,
            medicamento=medicamento,
            cantidad_prescrita=cantidad,
            posologia=posologia,
            dias_tratamiento=30,
        )
        registrar_auditoria(
            request.user,
            'Generación de Caso Aleatorio (Constructor de Escenario)',
            f'{paciente.nombre_completo} ({paciente.rut}) / {receta.numero_receta}',
            valores_nuevos={'medicamento': medicamento.nombre_generico, 'tipo': tipo_rec},
        )

    return JsonResponse({
        'ok': True,
        'paciente': _serializar_paciente_escenario(paciente),
        'receta': _serializar_receta_escenario(receta),
    }, status=201)


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para gestionar el Banco de Pacientes.'
)
def banco_pacientes(request):
    """
    Archivo General Docente (Banco de Pacientes):
    Muestra todos los pacientes creados a nivel general, en qué escenarios participan,
    permite filtrar por escenario o libres (sin asignar), crear pacientes libres y asignarlos.
    """
    from django.db.models import Prefetch
    from ges.models import InscripcionGES, PatologiaGES

    q = request.GET.get('q', '').strip()
    filtro_esc = request.GET.get('escenario', '').strip()

    base_qs = (
        Paciente.objects.filter(activo=True)
        .annotate(
            total_recetas=Count('recetas', distinct=True),
            total_escenarios=Count('escenarios', distinct=True),
        )
        .prefetch_related(
            Prefetch(
                'inscripciones_ges',
                queryset=InscripcionGES.objects.filter(activa=True).select_related('patologia'),
                to_attr='programas_ges_activos',
            ),
            'escenarios',
        )
        .order_by('apellido_paterno', 'apellido_materno', 'nombres')
    )

    total_archivo = base_qs.count()
    total_libres = base_qs.filter(total_escenarios=0).count()
    escenario_activo = EscenarioSimulacion.obtener_activo()
    total_en_activo = (
        escenario_activo.pacientes.filter(activo=True).count() if escenario_activo is not None else 0
    )

    pacientes = base_qs
    if filtro_esc == 'libres':
        pacientes = pacientes.filter(total_escenarios=0)
    elif filtro_esc.isdigit():
        pacientes = pacientes.filter(escenarios__id=int(filtro_esc))

    if q:
        pacientes = pacientes.filter(
            Q(rut__icontains=q) |
            Q(nombres__icontains=q) |
            Q(apellido_paterno__icontains=q) |
            Q(apellido_materno__icontains=q)
        )

    pacientes_lista = list(pacientes)
    for p in pacientes_lista:
        p.escenarios_ids_csv = ','.join(str(e.pk) for e in p.escenarios.all())

    escenarios_todos = EscenarioSimulacion.objects.all().order_by('-activo', 'nombre')
    patologias_ges = PatologiaGES.objects.filter(activa=True).order_by('codigo')

    return render(request, 'core/banco_pacientes.html', {
        'pacientes': pacientes_lista,
        'escenarios_todos': escenarios_todos,
        'patologias_ges': patologias_ges,
        'previsiones': Paciente.Prevision.choices,
        'q': q,
        'filtro_esc': filtro_esc,
        'total_archivo': total_archivo,
        'total_libres': total_libres,
        'total_en_activo': total_en_activo,
    })


@rol_requerido(
    'admin',
    motivo='Solo el Administrador (Docente) está autorizado para asignar pacientes a escenarios.'
)
def banco_paciente_asignar_escenarios(request, pk):
    """Asigna o quita escenarios de simulación para un paciente desde el Banco de Pacientes."""
    if request.method != 'POST':
        return redirect('core:banco_pacientes')

    paciente = get_object_or_404(Paciente, pk=pk)
    nuevos_ids = {int(x) for x in request.POST.getlist('escenarios') if str(x).isdigit()}

    with transaction.atomic():
        anteriores_ids = set(paciente.escenarios.values_list('id', flat=True))
        escenarios_seleccionados = EscenarioSimulacion.objects.filter(id__in=nuevos_ids)
        paciente.escenarios.set(escenarios_seleccionados)

        # Si cambió su pertenencia en el escenario activo, notificar a sesiones abiertas sin F5
        esc_activo = EscenarioSimulacion.obtener_activo()
        if esc_activo is not None:
            estaba_en_activo = esc_activo.pk in anteriores_ids
            esta_en_activo = esc_activo.pk in nuevos_ids
            if estaba_en_activo != esta_en_activo:
                esc_activo.marcar_actualizado()

        nombres_nuevos = list(escenarios_seleccionados.values_list('nombre', flat=True))
        registrar_auditoria(
            request.user,
            'Asignación de Paciente a Escenarios',
            f'Paciente {paciente.rut} ({paciente.nombre_completo})',
            valores_anteriores={'escenarios_ids': sorted(anteriores_ids)},
            valores_nuevos={'escenarios': nombres_nuevos},
        )

    if nombres_nuevos:
        messages.success(
            request,
            f'Paciente {paciente.nombre_completo} asignado a: {", ".join(nombres_nuevos)}.'
        )
    else:
        messages.info(
            request,
            f'Paciente {paciente.nombre_completo} quedó libre (sin escenarios asignados).'
        )

    next_query = request.POST.get('next_query', '').strip()
    destino_banco = reverse('core:banco_pacientes')
    if next_query:
        params_seguros = {}
        parsed = parse_qs(next_query, keep_blank_values=False)
        for clave in ('q', 'escenario'):
            vals = parsed.get(clave)
            if vals and vals[0].strip():
                params_seguros[clave] = vals[0].strip()
        if params_seguros:
            return redirect(f'{destino_banco}?{urlencode(params_seguros)}')
    return redirect('core:banco_pacientes')
