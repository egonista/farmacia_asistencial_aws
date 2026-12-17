"""
Modelos del módulo de Medicamentos Controlados del Sistema CESFAM.
Libro Oficial Digital de Estupefacientes y Psicotrópicos (D.S. 404/405).
"""
from contextlib import contextmanager
from contextvars import ContextVar

from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.utils import timezone

_permitir_reinicio_libro: ContextVar[bool] = ContextVar('cesfam_permitir_reinicio_libro', default=False)


class LibroControladosQuerySet(models.QuerySet):
    """Bloquea modificaciones y borrados sobre el Libro Oficial de Controlados (D.S. 404/405)."""

    def update(self, **kwargs):
        raise PermissionDenied('El Libro Oficial de Controlados (D.S. 404/405) es inmutable y no permite editar asientos.')

    def delete(self):
        if not _permitir_reinicio_libro.get():
            raise PermissionDenied('El Libro Oficial de Controlados (D.S. 404/405) es inmutable y no permite eliminar asientos.')
        return super().delete()


class LibroControlados(models.Model):
    """
    Libro Oficial Digital de Medicamentos Controlados.
    Registro foliado de ingresos, egresos y saldos.
    """
    class TipoMovimiento(models.TextChoices):
        INGRESO = 'ingreso', 'Ingreso'
        EGRESO = 'egreso', 'Egreso (Dispensación)'
        MERMA = 'merma', 'Merma / Destrucción'
        DEVOLUCION = 'devolucion', 'Devolución'

    folio = models.PositiveIntegerField(
        unique=True,
        verbose_name='Folio',
        help_text='Número correlativo del registro'
    )
    medicamento = models.ForeignKey(
        'farmacia.Medicamento',
        on_delete=models.PROTECT,
        related_name='registros_controlados',
        verbose_name='Medicamento controlado'
    )
    lote = models.ForeignKey(
        'farmacia.Lote',
        on_delete=models.PROTECT,
        related_name='registros_controlados',
        verbose_name='Lote'
    )
    tipo_movimiento = models.CharField(
        max_length=20,
        choices=TipoMovimiento.choices,
        verbose_name='Tipo de movimiento'
    )
    cantidad = models.PositiveIntegerField(verbose_name='Cantidad')
    saldo_anterior = models.PositiveIntegerField(verbose_name='Saldo anterior')
    saldo_posterior = models.PositiveIntegerField(verbose_name='Saldo posterior')
    receta = models.ForeignKey(
        'dispensacion.Receta',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='registros_controlados',
        verbose_name='Receta (si aplica)'
    )
    paciente = models.ForeignKey(
        'core.Paciente',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='registros_controlados',
        verbose_name='Paciente'
    )
    quimico_responsable = models.ForeignKey(
        'core.Usuario',
        on_delete=models.PROTECT,
        related_name='registros_controlados',
        verbose_name='Químico farmacéutico responsable'
    )
    verificacion_2fa = models.BooleanField(
        default=False,
        verbose_name='Verificación 2FA realizada',
        help_text='Indica si se verificó el segundo factor (TOTP/PIN)'
    )
    firma_qf = models.TextField(
        blank=True,
        default='',
        verbose_name='Firma manuscrita Q.F.'
    )
    observaciones = models.TextField(blank=True, verbose_name='Observaciones')
    fecha_registro = models.DateTimeField(auto_now_add=True, verbose_name='Fecha de registro')

    objects = LibroControladosQuerySet.as_manager()

    class Meta:
        verbose_name = 'Registro de controlado'
        verbose_name_plural = 'Libro de controlados'
        ordering = ['folio']

    def save(self, *args, **kwargs):
        if not self._state.adding and self.pk is not None:
            raise PermissionDenied('Los asientos del Libro Oficial de Controlados (D.S. 404/405) no pueden ser modificados.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if not _permitir_reinicio_libro.get():
            raise PermissionDenied('Los asientos del Libro Oficial de Controlados (D.S. 404/405) no pueden ser eliminados.')
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f'Folio {self.folio} - {self.get_tipo_movimiento_display()} {self.medicamento.nombre_generico} x{self.cantidad}'

    @classmethod
    @contextmanager
    def permitir_reinicio_docente(cls):
        """Habilita exclusivamente la reversión controlada durante reinicio de taller docente."""
        token = _permitir_reinicio_libro.set(True)
        try:
            yield
        finally:
            _permitir_reinicio_libro.reset(token)

    @classmethod
    def siguiente_folio(cls):
        """Retorna el próximo folio disponible con bloqueo de fila si hay transacción atómica activa."""
        qs = cls.objects.order_by('-folio')
        if transaction.get_connection().in_atomic_block:
            qs = qs.select_for_update()
        ultimo = qs.first()
        return (ultimo.folio + 1) if ultimo else 1
