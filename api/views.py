"""
Vistas API REST del Sistema CESFAM Farmacia (CRUD endurecido + RBAC + JWT).
"""
from django.db.models.deletion import ProtectedError
from rest_framework import viewsets, serializers, status
from rest_framework.permissions import IsAuthenticated, BasePermission, SAFE_METHODS
from rest_framework.response import Response

from core.models import Paciente
from core.utils import validar_rut, formatear_rut, limpiar_firma_base64
from farmacia.models import Medicamento, Lote, CategoriaMedicamento
from dispensacion.models import Receta, Dispensacion


class EsPersonalFarmaciaOAdmin(BasePermission):
    """
    Bloquea con HTTP 403 Forbidden al Personal Clínico en endpoints de
    pacientes, recetas, dispensaciones y lotes internos de bodega.
    """
    message = 'El Personal Clínico solo tiene acceso de consulta al catálogo de medicamentos.'

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and request.user.rol in ('admin', 'quimico', 'tecnico')
        )


class LecturaAutenticadaEscrituraAdminOQF(BasePermission):
    """
    Permite consulta (GET/HEAD/OPTIONS) a cualquier usuario autenticado, pero restringe
    creación, modificación y eliminación del arsenal/categorías a Administrador y Q.F.
    """
    message = 'Solo el Administrador o el Químico Farmacéutico pueden modificar el catálogo farmacológico.'

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        if request.method in SAFE_METHODS:
            return True
        return request.user.rol in ('admin', 'quimico')


class PermisoPacientesAPI(BasePermission):
    """
    Alinea /api/pacientes/ con la matriz RBAC web:
    - Personal Clínico: bloqueado (403).
    - Técnico en Farmacia: solo lectura (GET).
    - Químico Farmacéutico: lectura, creación y edición (sin DELETE).
    - Administrador: acceso completo.
    """
    message = 'Su rol no tiene permisos para ejecutar esta operación sobre el padrón de pacientes.'

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        rol = request.user.rol
        if rol not in ('admin', 'quimico', 'tecnico'):
            return False
        if request.method in SAFE_METHODS:
            return True
        if request.method == 'DELETE':
            return rol == 'admin'
        return rol in ('admin', 'quimico')


class PermisoLotesAPI(BasePermission):
    """
    Alinea /api/lotes/ con la matriz RBAC web (sin DELETE físico):
    - Personal Clínico: bloqueado (403).
    - Técnico en Farmacia: solo lectura (GET).
    - Químico Farmacéutico y Administrador: lectura, creación y edición controlada.
    """
    message = 'Solo el Administrador o el Químico Farmacéutico pueden modificar lotes vía API.'

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        rol = request.user.rol
        if rol not in ('admin', 'quimico', 'tecnico'):
            return False
        if request.method in SAFE_METHODS:
            return True
        return rol in ('admin', 'quimico')


class PermisoRecetasAPI(BasePermission):
    """
    Alinea /api/recetas/ con la matriz RBAC web (sin DELETE físico):
    - Personal Clínico: bloqueado (403).
    - Técnico en Farmacia: lectura y alta (POST), bloqueado en edición (PUT/PATCH).
    - Químico Farmacéutico y Administrador: lectura, alta y edición controlada.
    """
    message = 'Su rol no tiene permisos para modificar recetas médicas vía API.'

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        rol = request.user.rol
        if rol not in ('admin', 'quimico', 'tecnico'):
            return False
        if request.method in SAFE_METHODS or request.method == 'POST':
            return True
        return rol in ('admin', 'quimico')


class PermisoDispensacionesAPI(BasePermission):
    """
    Alinea /api/dispensaciones/ con la matriz RBAC web (inmutable: solo GET y POST):
    - Personal Clínico: bloqueado (403).
    - Administrador: solo lectura/supervisión (GET).
    - Químico Farmacéutico y Técnico en Farmacia: lectura y registro (POST).
    """
    message = 'Solo el Químico Farmacéutico y el Técnico en Farmacia pueden registrar dispensaciones.'

    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        rol = request.user.rol
        if rol not in ('admin', 'quimico', 'tecnico'):
            return False
        if request.method in SAFE_METHODS:
            return True
        if request.method == 'POST':
            return rol in ('quimico', 'tecnico')
        return False


class CategoriaMedicamentoSerializer(serializers.ModelSerializer):
    class Meta:
        model = CategoriaMedicamento
        fields = ('id', 'nombre', 'descripcion', 'es_controlado')
        read_only_fields = ('id',)


class MedicamentoSerializer(serializers.ModelSerializer):
    stock_total = serializers.ReadOnlyField()
    en_quiebre = serializers.ReadOnlyField()
    categoria_nombre = serializers.CharField(source='categoria.nombre', read_only=True)

    class Meta:
        model = Medicamento
        fields = (
            'id',
            'codigo',
            'nombre_generico',
            'nombre_comercial',
            'concentracion',
            'forma_farmaceutica',
            'unidad_medida',
            'categoria',
            'categoria_nombre',
            'stock_minimo',
            'stock_maximo',
            'requiere_receta',
            'es_controlado',
            'tipo_control',
            'activo',
            'stock_total',
            'en_quiebre',
            'fecha_creacion',
            'fecha_modificacion',
        )
        read_only_fields = ('id', 'fecha_creacion', 'fecha_modificacion')

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if 'codigo' in data and isinstance(data['codigo'], str):
            data['codigo'] = data['codigo'].strip().upper()
        return super().to_internal_value(data)

    def validate_codigo(self, value):
        qs = Medicamento.objects.filter(codigo__iexact=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(f'Ya existe un medicamento registrado con el código "{value}".')
        return value

    def validate(self, attrs):
        stock_min = attrs.get('stock_minimo', getattr(self.instance, 'stock_minimo', 10))
        stock_max = attrs.get('stock_maximo', getattr(self.instance, 'stock_maximo', 1000))
        if stock_min > stock_max:
            raise serializers.ValidationError({
                'stock_minimo': 'El stock mínimo no puede ser mayor que el stock máximo.'
            })
        return attrs


class LoteSerializer(serializers.ModelSerializer):
    dias_para_vencer = serializers.ReadOnlyField()
    alerta_vencimiento = serializers.ReadOnlyField()

    class Meta:
        model = Lote
        fields = (
            'id',
            'medicamento',
            'numero_lote',
            'fecha_fabricacion',
            'fecha_vencimiento',
            'cantidad_inicial',
            'cantidad_actual',
            'ubicacion',
            'proveedor',
            'precio_unitario',
            'activo',
            'en_cuarentena',
            'motivo_cuarentena',
            'fecha_cuarentena',
            'usuario_cuarentena',
            'fecha_registro',
            'dias_para_vencer',
            'alerta_vencimiento',
        )
        read_only_fields = (
            'id',
            'cantidad_actual',
            'en_cuarentena',
            'motivo_cuarentena',
            'fecha_cuarentena',
            'usuario_cuarentena',
            'fecha_registro',
        )

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if 'numero_lote' in data and isinstance(data['numero_lote'], str):
            data['numero_lote'] = data['numero_lote'].strip().upper()
        return super().to_internal_value(data)

    def validate_cantidad_inicial(self, value):
        if value <= 0:
            raise serializers.ValidationError('La cantidad inicial del lote debe ser mayor a cero.')
        return value

    def validate(self, attrs):
        f_fab = attrs.get('fecha_fabricacion', getattr(self.instance, 'fecha_fabricacion', None))
        f_venc = attrs.get('fecha_vencimiento', getattr(self.instance, 'fecha_vencimiento', None))
        if f_fab and f_venc and f_venc <= f_fab:
            raise serializers.ValidationError({
                'fecha_vencimiento': 'La fecha de vencimiento debe ser posterior a la fecha de fabricación.'
            })
        return attrs

    def create(self, validated_data):
        validated_data['cantidad_actual'] = validated_data['cantidad_inicial']
        return super().create(validated_data)


class PacienteSerializer(serializers.ModelSerializer):
    nombre_completo = serializers.ReadOnlyField()

    class Meta:
        model = Paciente
        fields = (
            'id',
            'rut',
            'nombres',
            'apellido_paterno',
            'apellido_materno',
            'nombre_completo',
            'fecha_nacimiento',
            'sexo',
            'direccion',
            'telefono',
            'email',
            'prevision',
            'cronico',
            'tercero_autorizado_nombre',
            'tercero_autorizado_rut',
            'tercero_autorizado_parentesco',
            'activo',
            'fecha_inscripcion',
        )
        read_only_fields = ('id', 'fecha_inscripcion')

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if 'rut' in data and isinstance(data['rut'], str) and validar_rut(data['rut']):
            data['rut'] = formatear_rut(data['rut'])
        if 'tercero_autorizado_rut' in data and isinstance(data['tercero_autorizado_rut'], str) and validar_rut(data['tercero_autorizado_rut']):
            data['tercero_autorizado_rut'] = formatear_rut(data['tercero_autorizado_rut'])
        return super().to_internal_value(data)

    def validate_rut(self, value):
        if not validar_rut(value):
            raise serializers.ValidationError('RUT chileno inválido (verifique dígito verificador Módulo 11).')
        return formatear_rut(value)

    def validate_tercero_autorizado_rut(self, value):
        if value and not validar_rut(value):
            raise serializers.ValidationError('RUT del tercero autorizado inválido (Módulo 11).')
        return formatear_rut(value) if value else ''


class RecetaSerializer(serializers.ModelSerializer):
    esta_vigente = serializers.ReadOnlyField()

    class Meta:
        model = Receta
        fields = (
            'id',
            'numero_receta',
            'paciente',
            'medico',
            'tipo',
            'estado',
            'diagnostico',
            'fecha_emision',
            'fecha_vencimiento',
            'observaciones',
            'autorizada_qf',
            'qf_autorizador',
            'fecha_autorizacion_qf',
            'firma_qf',
            'fecha_registro',
            'esta_vigente',
        )
        read_only_fields = (
            'id',
            'estado',
            'autorizada_qf',
            'qf_autorizador',
            'fecha_autorizacion_qf',
            'firma_qf',
            'fecha_registro',
        )

    def get_fields(self):
        fields = super().get_fields()
        if self.instance is not None:
            fields['tipo'].read_only = True
            fields['paciente'].read_only = True
        return fields

    def validate(self, attrs):
        paciente = attrs.get('paciente', getattr(self.instance, 'paciente', None))
        medico = attrs.get('medico', getattr(self.instance, 'medico', None))
        if paciente is not None and not paciente.activo:
            raise serializers.ValidationError({
                'paciente': 'No se puede asociar una receta a un paciente inactivo.'
            })
        if medico is not None and not medico.habilitado:
            raise serializers.ValidationError({
                'medico': 'El médico prescriptor seleccionado se encuentra inhabilitado.'
            })
        emision = attrs.get('fecha_emision', getattr(self.instance, 'fecha_emision', None))
        vencimiento = attrs.get('fecha_vencimiento', getattr(self.instance, 'fecha_vencimiento', None))
        if emision and vencimiento and vencimiento < emision:
            raise serializers.ValidationError({
                'fecha_vencimiento': 'La fecha de vencimiento no puede ser anterior a la emisión.'
            })
        return attrs


class DispensacionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Dispensacion
        fields = (
            'id',
            'receta',
            'usuario_dispensador',
            'retiro_tercero',
            'tercero_autorizado',
            'copago',
            'observaciones',
            'firma_dispensador',
            'fecha',
        )
        read_only_fields = ('id', 'usuario_dispensador', 'fecha')

    def validate_copago(self, value):
        if value != 0:
            raise serializers.ValidationError('La dispensación en CESFAM (APS) es 100% gratuita ($0 copago).')
        return value

    def validate(self, attrs):
        receta = attrs.get('receta')
        request = self.context.get('request')
        if receta is not None:
            if receta.estado == Receta.EstadoReceta.DISPENSADA_TOTAL:
                raise serializers.ValidationError({
                    'receta': 'Esta receta ya fue dispensada en su totalidad.'
                })
            if not receta.esta_vigente or receta.esta_vencida:
                raise serializers.ValidationError({
                    'receta': 'La receta se encuentra vencida o anulada y no puede dispensarse.'
                })
            if receta.tiene_error_normativo:
                raise serializers.ValidationError({
                    'receta': 'La receta presenta inconsistencia normativa (medicamento controlado en receta no controlada).'
                })
            if (
                request is not None
                and receta.es_controlada
                and not receta.autorizada_qf
                and getattr(request.user, 'rol', None) == 'tecnico'
            ):
                raise serializers.ValidationError({
                    'receta': 'Una receta controlada requiere autorización previa del Químico Farmacéutico.'
                })
        if attrs.get('retiro_tercero') and not attrs.get('tercero_autorizado'):
            raise serializers.ValidationError({
                'tercero_autorizado': 'Debe indicar el tercero autorizado cuando retiro_tercero es verdadero.'
            })
        if 'firma_dispensador' in attrs:
            attrs['firma_dispensador'] = limpiar_firma_base64(attrs.get('firma_dispensador', ''))
        return attrs


class ProtegerEliminacionConRelacionesMixin:
    """Evita HTTP 500 por ProtectedError al eliminar registros con historial/relaciones."""

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {
                    'detail': (
                        'No es posible eliminar este registro porque posee lotes, '
                        'recetas o movimientos asociados en el sistema.'
                    )
                },
                status=status.HTTP_409_CONFLICT,
            )


class CategoriaMedicamentoViewSet(ProtegerEliminacionConRelacionesMixin, viewsets.ModelViewSet):
    queryset = CategoriaMedicamento.objects.all()
    serializer_class = CategoriaMedicamentoSerializer
    permission_classes = [IsAuthenticated, LecturaAutenticadaEscrituraAdminOQF]


class MedicamentoViewSet(ProtegerEliminacionConRelacionesMixin, viewsets.ModelViewSet):
    queryset = Medicamento.objects.filter(activo=True).select_related('categoria')
    serializer_class = MedicamentoSerializer
    permission_classes = [IsAuthenticated, LecturaAutenticadaEscrituraAdminOQF]
    filterset_fields = ['categoria', 'es_controlado', 'activo']
    search_fields = ['codigo', 'nombre_generico', 'nombre_comercial']


class LoteViewSet(viewsets.ModelViewSet):
    queryset = Lote.objects.filter(activo=True).order_by('fecha_vencimiento')
    serializer_class = LoteSerializer
    permission_classes = [IsAuthenticated, PermisoLotesAPI]
    http_method_names = ['get', 'post', 'put', 'patch', 'head', 'options']
    filterset_fields = ['medicamento', 'ubicacion', 'activo']


class PacienteViewSet(ProtegerEliminacionConRelacionesMixin, viewsets.ModelViewSet):
    queryset = Paciente.objects.filter(activo=True)
    serializer_class = PacienteSerializer
    permission_classes = [IsAuthenticated, PermisoPacientesAPI]
    search_fields = ['rut', 'nombres', 'apellido_paterno']


class RecetaViewSet(viewsets.ModelViewSet):
    queryset = Receta.objects.all()
    serializer_class = RecetaSerializer
    permission_classes = [IsAuthenticated, PermisoRecetasAPI]
    http_method_names = ['get', 'post', 'put', 'patch', 'head', 'options']
    filterset_fields = ['estado', 'tipo', 'paciente']


class DispensacionViewSet(viewsets.ModelViewSet):
    queryset = Dispensacion.objects.all()
    serializer_class = DispensacionSerializer
    permission_classes = [IsAuthenticated, PermisoDispensacionesAPI]
    http_method_names = ['get', 'post', 'head', 'options']

    def perform_create(self, serializer):
        serializer.save(usuario_dispensador=self.request.user)
