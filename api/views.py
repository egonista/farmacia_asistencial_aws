"""
Vistas API REST del Sistema CESFAM Farmacia (CRUD completo + JWT).
"""
from rest_framework import viewsets, serializers
from rest_framework.permissions import IsAuthenticated, BasePermission, SAFE_METHODS

from core.models import Paciente
from core.utils import validar_rut, formatear_rut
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


class CategoriaMedicamentoSerializer(serializers.ModelSerializer):
    class Meta:
        model = CategoriaMedicamento
        fields = '__all__'


class MedicamentoSerializer(serializers.ModelSerializer):
    stock_total = serializers.ReadOnlyField()
    en_quiebre = serializers.ReadOnlyField()
    categoria_nombre = serializers.CharField(source='categoria.nombre', read_only=True)

    class Meta:
        model = Medicamento
        fields = '__all__'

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
        stock_min = attrs.get('stock_minimo', getattr(self.instance, 'stock_minimo', 0))
        stock_max = attrs.get('stock_maximo', getattr(self.instance, 'stock_maximo', 0))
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
        fields = '__all__'

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if 'numero_lote' in data and isinstance(data['numero_lote'], str):
            data['numero_lote'] = data['numero_lote'].strip().upper()
        return super().to_internal_value(data)

    def validate_cantidad_actual(self, value):
        if value < 0:
            raise serializers.ValidationError('La cantidad actual no puede ser negativa.')
        return value


class PacienteSerializer(serializers.ModelSerializer):
    nombre_completo = serializers.ReadOnlyField()

    class Meta:
        model = Paciente
        fields = '__all__'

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
        fields = '__all__'
        read_only_fields = ('autorizada_qf', 'qf_autorizador', 'fecha_autorizacion_qf', 'firma_qf')

    def validate(self, attrs):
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
        fields = '__all__'

    def validate_copago(self, value):
        if value != 0:
            raise serializers.ValidationError('La dispensación en CESFAM (APS) es 100% gratuita ($0 copago).')
        return value


class CategoriaMedicamentoViewSet(viewsets.ModelViewSet):
    queryset = CategoriaMedicamento.objects.all()
    serializer_class = CategoriaMedicamentoSerializer
    permission_classes = [IsAuthenticated, LecturaAutenticadaEscrituraAdminOQF]


class MedicamentoViewSet(viewsets.ModelViewSet):
    queryset = Medicamento.objects.filter(activo=True).select_related('categoria')
    serializer_class = MedicamentoSerializer
    permission_classes = [IsAuthenticated, LecturaAutenticadaEscrituraAdminOQF]
    filterset_fields = ['categoria', 'es_controlado', 'activo']
    search_fields = ['codigo', 'nombre_generico', 'nombre_comercial']


class LoteViewSet(viewsets.ModelViewSet):
    queryset = Lote.objects.filter(activo=True).order_by('fecha_vencimiento')
    serializer_class = LoteSerializer
    permission_classes = [IsAuthenticated, EsPersonalFarmaciaOAdmin]
    filterset_fields = ['medicamento', 'ubicacion', 'activo']


class PacienteViewSet(viewsets.ModelViewSet):
    queryset = Paciente.objects.filter(activo=True)
    serializer_class = PacienteSerializer
    permission_classes = [IsAuthenticated, EsPersonalFarmaciaOAdmin]
    search_fields = ['rut', 'nombres', 'apellido_paterno']


class RecetaViewSet(viewsets.ModelViewSet):
    queryset = Receta.objects.all()
    serializer_class = RecetaSerializer
    permission_classes = [IsAuthenticated, EsPersonalFarmaciaOAdmin]
    filterset_fields = ['estado', 'tipo', 'paciente']


class DispensacionViewSet(viewsets.ModelViewSet):
    queryset = Dispensacion.objects.all()
    serializer_class = DispensacionSerializer
    permission_classes = [IsAuthenticated, EsPersonalFarmaciaOAdmin]
