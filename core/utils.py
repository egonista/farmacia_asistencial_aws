"""
Utilidades comunes del sistema CESFAM Farmacia.
Incluye: Validación de RUT chileno, cifrado Fernet, helpers varios.
"""
import base64
import hashlib
import logging
import os
import re
from contextvars import ContextVar
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

_current_request_ip: ContextVar[str] = ContextVar('cesfam_current_request_ip', default='127.0.0.1')


def obtener_ip_cliente(request) -> str:
    """Obtiene la IP real del cliente respetando X-Forwarded-For (Nginx / AWS)."""
    if request is None:
        return get_current_request_ip()
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if x_forwarded_for:
        primera = x_forwarded_for.split(',')[0].strip()
        if primera:
            return primera[:45]
    return (request.META.get('REMOTE_ADDR') or '127.0.0.1')[:45]


def set_current_request_ip(ip: str):
    """Guarda en contexto la IP del request actual para auditoría inmutable."""
    return _current_request_ip.set((ip or '127.0.0.1')[:45])


def reset_current_request_ip(token):
    """Restaura la IP de contexto al finalizar el request."""
    _current_request_ip.reset(token)


def get_current_request_ip() -> str:
    """Retorna la IP del request activo (o 127.0.0.1 fuera de ciclo HTTP)."""
    return _current_request_ip.get() or '127.0.0.1'


# ============================================================
# VALIDACIÓN DE RUT CHILENO (Módulo 11)
# ============================================================

def limpiar_rut(rut: str) -> str:
    """Limpia un RUT eliminando puntos, guiones y espacios."""
    return re.sub(r'[.\-\s]', '', rut).upper()


def calcular_digito_verificador(cuerpo: str) -> str:
    """
    Calcula el dígito verificador de un RUT chileno usando el Módulo 11.
    
    Algoritmo:
    1. Se toma el cuerpo numérico del RUT (sin dígito verificador).
    2. Se multiplica cada dígito por los factores [2,3,4,5,6,7] de derecha a izquierda, cíclicamente.
    3. Se suma todo y se calcula 11 - (suma mod 11).
    4. Si el resultado es 11 -> '0', si es 10 -> 'K', de lo contrario el dígito.
    """
    suma = 0
    multiplicador = 2
    for digito in reversed(cuerpo):
        suma += int(digito) * multiplicador
        multiplicador = multiplicador + 1 if multiplicador < 7 else 2
    resto = 11 - (suma % 11)
    if resto == 11:
        return '0'
    elif resto == 10:
        return 'K'
    return str(resto)


def validar_rut(rut: str) -> bool:
    """
    Valida un RUT chileno completo (con dígito verificador).
    Acepta formatos: '12345678-9', '12.345.678-9', '123456789'.
    Retorna True si el RUT es válido.
    """
    if not rut:
        return False
    
    rut_limpio = limpiar_rut(rut)
    
    if len(rut_limpio) < 2:
        return False
    
    cuerpo = rut_limpio[:-1]
    dv_ingresado = rut_limpio[-1]
    
    if not cuerpo.isdigit():
        return False
    
    if len(cuerpo) < 7 or len(cuerpo) > 8:
        return False
    
    dv_calculado = calcular_digito_verificador(cuerpo)
    return dv_ingresado == dv_calculado


def formatear_rut(rut: str) -> str:
    """Formatea un RUT limpio al formato XX.XXX.XXX-X."""
    rut_limpio = limpiar_rut(rut)
    if len(rut_limpio) < 2:
        return rut
    cuerpo = rut_limpio[:-1]
    dv = rut_limpio[-1]
    # Formatear con puntos
    cuerpo_formateado = ''
    for i, c in enumerate(reversed(cuerpo)):
        if i > 0 and i % 3 == 0:
            cuerpo_formateado = '.' + cuerpo_formateado
        cuerpo_formateado = c + cuerpo_formateado
    return f'{cuerpo_formateado}-{dv}'


# ============================================================
# CIFRADO SIMÉTRICO (Fernet / AES) - Ley N° 21.719
# ============================================================

FERNET_TOKEN_PREFIX = 'gAAAAAB'


def generar_clave_fernet() -> bytes:
    """Genera una nueva clave Fernet (base64)."""
    return Fernet.generate_key()


def es_token_fernet(valor) -> bool:
    """Indica si el valor almacenado ya corresponde a un token Fernet."""
    return isinstance(valor, str) and valor.startswith(FERNET_TOKEN_PREFIX)


def _obtener_clave_fernet(clave=None) -> bytes:
    """
    Resuelve la clave Fernet activa:
    1) Clave explícita entregada por parámetro.
    2) settings.FERNET_KEY desde entorno (.env en AWS).
    3) Derivación determinista desde SECRET_KEY solo como respaldo en entornos locales/tests sin FERNET_KEY.
    """
    if clave is not None:
        return clave.encode('utf-8') if isinstance(clave, str) else clave
    from django.conf import settings
    env_key = getattr(settings, 'FERNET_KEY', '')
    if isinstance(env_key, bytes):
        env_key_clean = env_key.strip()
        if env_key_clean:
            return env_key_clean
    elif isinstance(env_key, str) and env_key.strip():
        return env_key.strip().encode('utf-8')
    secret = str(getattr(settings, 'SECRET_KEY', 'cesfam-local-fallback'))
    digest = hashlib.sha256(f'cesfam-fernet:{secret}'.encode('utf-8')).digest()
    return base64.urlsafe_b64encode(digest)


def cifrar_dato(dato: str, clave: bytes = None) -> str:
    """
    Cifra un dato sensible usando Fernet (AES-128-CBC + HMAC-SHA256).
    Cumple con Ley N° 21.719 de protección de datos personales.
    """
    f = Fernet(_obtener_clave_fernet(clave))
    return f.encrypt(dato.encode('utf-8')).decode('utf-8')


def descifrar_dato(dato_cifrado: str, clave: bytes = None) -> str:
    """
    Descifra un dato protegido con Fernet.
    """
    f = Fernet(_obtener_clave_fernet(clave))
    return f.decrypt(dato_cifrado.encode('utf-8')).decode('utf-8')


def cifrar_dato_seguro(valor, clave: bytes = None):
    """
    Cifra de forma idempotente y retrocompatible:
    - Valores vacíos o None se retornan sin alterar.
    - Valores que ya comienzan por 'gAAAAAB' no se vuelven a cifrar.
    - Si la clave configurada es inválida, registra advertencia sin provocar error 500.
    """
    if valor is None or valor == '':
        return valor
    texto = str(valor)
    if es_token_fernet(texto):
        return texto
    try:
        return cifrar_dato(texto, clave=clave)
    except Exception:
        logger.warning('No fue posible cifrar un campo con FERNET_KEY; se conserva el valor sin interrumpir la operación.')
        return texto


def descifrar_dato_seguro(valor, clave: bytes = None):
    """
    Descifra de forma retrocompatible:
    - Valores vacíos, None o que no comienzan por 'gAAAAAB' se retornan tal cual (texto plano legado en RDS).
    - Si el token no puede descifrarse (clave rotada o dato legado), retorna el valor sin lanzar excepción.
    """
    if valor is None or valor == '':
        return valor
    if not isinstance(valor, str) or not es_token_fernet(valor):
        return valor
    try:
        return descifrar_dato(valor, clave=clave)
    except (InvalidToken, ValueError, TypeError):
        logger.warning('No fue posible descifrar un token Fernet almacenado; se retorna valor sin interrumpir la lectura.')
        return valor


# ============================================================
# AUDITORÍA INMUTABLE (PostgreSQL JSONB + Respaldo Opcional)
# ============================================================

def registrar_auditoria(usuario, accion, entidad, valores_anteriores=None, valores_nuevos=None, ip=None):
    """
    Registra un evento de auditoría inmutable en PostgreSQL (tabla core_auditoriainmutable con JSONB).
    Patrón append-only: los registros nunca se modifican ni eliminan.
    """
    ip_efectiva = (ip or get_current_request_ip() or '127.0.0.1')[:45]
    user_obj = usuario if hasattr(usuario, 'id') and getattr(usuario, 'id', None) else None
    username_str = getattr(usuario, 'username', str(usuario))
    rol_str = getattr(usuario, 'rol', 'sistema')

    # 1. Registro primario en PostgreSQL (JSONB)
    try:
        from core.models import AuditoriaInmutable
        AuditoriaInmutable.objects.create(
            ip_origen=ip_efectiva,
            usuario=user_obj,
            usuario_username=username_str,
            rol=rol_str,
            accion=accion,
            entidad_afectada=entidad,
            valores_anteriores=valores_anteriores or {},
            valores_nuevos=valores_nuevos or {},
        )
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f'Error registrando auditoría PostgreSQL: {e}')

    # 2. Sincronización secundaria opcional (solo si hay MONGODB_URI explícito o en entorno SQLite/pruebas)
    from django.conf import settings as django_settings
    if os.environ.get('MONGODB_URI', '').strip() or getattr(django_settings, 'DB_ENGINE', 'sqlite') != 'postgresql':
        try:
            from core.mongo_client import get_mongo_db
            db = get_mongo_db()
            if db is not None:
                db.auditoria_inmutable.insert_one({
                    'timestamp': datetime.now(timezone.utc).isoformat(),
                    'ip_origen': ip_efectiva,
                    'usuario_id': user_obj.id if user_obj else 0,
                    'usuario_username': username_str,
                    'rol': rol_str,
                    'accion': accion,
                    'entidad_afectada': entidad,
                    'valores_anteriores': valores_anteriores or {},
                    'valores_nuevos': valores_nuevos or {},
                })
        except Exception:
            pass


def registrar_auditoria_libro_controlados(usuario, registro, origen):
    """
    Registra explícitamente en AuditoriaInmutable cada asiento automático en el
    Libro Oficial de Controlados (Folio #X, medicamento, lote y variación de saldo),
    permitiendo al Administrador (Docente) supervisarlo desde /auditoria/ sin acceder
    operativamente a /controlados/libro/.
    """
    qf_resp = getattr(registro, 'quimico_responsable', None)
    qf_nombre = (
        qf_resp.get_full_name() or qf_resp.username
        if qf_resp is not None
        else ''
    )
    valores_nuevos = {
        'saldo': registro.saldo_posterior,
        'folio_controlados': f'#{registro.folio}',
        'medicamento': str(registro.medicamento),
        'lote': registro.lote.numero_lote,
        'cantidad': registro.cantidad,
        'origen': origen,
        'quimico_responsable': qf_nombre,
        'firma_registrada': bool(getattr(registro, 'firma_qf', '')),
    }
    if getattr(registro, 'receta_id', None):
        valores_nuevos['receta'] = registro.receta.numero_receta
    if getattr(registro, 'paciente_id', None):
        valores_nuevos['paciente'] = str(registro.paciente)

    registrar_auditoria(
        usuario,
        f'Asiento automático en Libro de Controlados ({origen})',
        f'Folio #{registro.folio} — {registro.medicamento.nombre_generico}',
        valores_anteriores={'saldo': registro.saldo_anterior},
        valores_nuevos=valores_nuevos,
    )


# ============================================================
# HELPERS DE FECHA
# ============================================================

def dias_hasta_vencimiento(fecha_vencimiento):
    """Calcula los días restantes hasta la fecha de vencimiento (hora local Chile)."""
    from django.utils import timezone as dj_tz
    if isinstance(fecha_vencimiento, datetime):
        fecha_vencimiento = fecha_vencimiento.date()
    return (fecha_vencimiento - dj_tz.localdate()).days


def limpiar_firma_base64(raw_data, max_len=240000):
    """
    Valida y sanitiza una firma manuscrita enviada como Data URL PNG base64.
    Retorna '' si viene vacía o no cumple formato seguro.
    """
    if not raw_data or not isinstance(raw_data, str):
        return ''
    data = raw_data.strip()
    if len(data) > max_len:
        return ''
    if not data.startswith('data:image/png;base64,'):
        return ''
    b64_part = data[len('data:image/png;base64,'):]
    if not b64_part or not re.fullmatch(r'[A-Za-z0-9+/=\s]+', b64_part):
        return ''
    return data


# ============================================================
# HELPERS DE ESCENARIOS DE SIMULACIÓN Y ROL EFECTIVO
# ============================================================

def obtener_rol_efectivo(request):
    """
    Retorna el rol efectivo de la sesión activa (considerando /simular-rol/
    y el rol autenticado en request.user).
    """
    if not getattr(request, 'user', None) or not request.user.is_authenticated:
        return None
    rol_sesion = request.session.get('rol_simulado')
    if rol_sesion in ('admin', 'quimico', 'tecnico', 'clinico') and rol_sesion == request.user.rol:
        return rol_sesion
    return getattr(request.user, 'rol', None)


def obtener_filtro_escenario(request):
    """
    Determina el escenario activo y si la vista actual debe filtrar por él:
    - Técnico y Q.F.: filtran estrictamente por el escenario activo (si existe).
    - Administrador: filtra por el escenario activo por defecto ('escenario')
      para visualizar cambios al instante, o muestra todo si pasa ?vista=completo.
    Retorna tupla: (escenario_activo, filtrar_por_escenario, vista_actual).
    """
    from core.models import EscenarioSimulacion

    escenario_activo = EscenarioSimulacion.obtener_activo()
    rol = obtener_rol_efectivo(request)

    if escenario_activo is None:
        return None, False, 'completo'

    if rol == 'admin':
        vista = request.GET.get('vista', 'escenario').strip()
        if vista == 'completo':
            return escenario_activo, False, 'completo'
        return escenario_activo, True, 'escenario'

    if rol in ('tecnico', 'quimico'):
        return escenario_activo, True, 'escenario'

    return escenario_activo, False, 'escenario'


def generar_rut_unico_paciente():
    """Genera un RUT chileno válido (Módulo 11) que no exista aún en Paciente."""
    import random
    from core.models import Paciente

    for _ in range(100):
        cuerpo = str(random.randint(15000000, 24999999))
        dv = calcular_digito_verificador(cuerpo)
        rut_fmt = formatear_rut(f'{cuerpo}{dv}')
        if not Paciente.objects.filter(rut=rut_fmt).exists():
            return rut_fmt
    raise RuntimeError('No fue posible generar un RUT chileno único.')
