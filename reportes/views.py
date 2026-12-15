"""
Vistas del módulo Reportes del Sistema CESFAM Farmacia.
Dashboard gerencial, exportación PDF/Excel.
"""
import io
from datetime import date, timedelta

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone

from dispensacion.models import Dispensacion, Receta
from farmacia.models import Medicamento, Lote, CategoriaMedicamento
from controlados.models import LibroControlados
from carros_clinicos.models import ConsumoCarroClinico
from core.models import AuditoriaInmutable, EscenarioSimulacion
from core.decorators import rol_requerido


_PREFIJOS_FORMULA_EXCEL = ('=', '+', '-', '@', '\t', '\r', '\n')


def _sanitizar_celda_excel(valor):
    """Previene inyección de fórmulas en Excel anteponiendo apóstrofo a prefijos peligrosos."""
    if isinstance(valor, str) and valor:
        if valor[0] in _PREFIJOS_FORMULA_EXCEL or valor.lstrip()[:1] in ('=', '+', '-', '@'):
            return f"'{valor}"
    return valor


@rol_requerido(
    'admin', 'quimico',
    motivo='Los reportes gerenciales y normativos están reservados al Administrador y al Químico Farmacéutico.'
)
def index(request):
    """Dashboard gerencial con KPIs y reportes."""
    return render(request, 'reportes/index.html')


@rol_requerido(
    'admin', 'quimico',
    motivo='La exportación global de reportes PDF está reservada al Administrador y al Químico Farmacéutico.'
)
def exportar_pdf(request):
    """Exportar reporte a PDF."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=letter)
    styles = getSampleStyleSheet()
    elements = []

    # Título
    hoy_cl = timezone.localdate()
    elements.append(Paragraph('CESFAM Farmacia - Reporte de Stock', styles['Title']))
    elements.append(Paragraph(f'Fecha: {hoy_cl.strftime("%d/%m/%Y")}', styles['Normal']))
    elements.append(Spacer(1, 20))

    # Tabla de medicamentos
    data = [['Código', 'Medicamento', 'Concentración', 'Stock Total', 'Stock Mín.', 'Estado']]
    quiebre_rows = []
    for idx, med in enumerate(Medicamento.objects.filter(activo=True), start=1):
        estado = 'QUIEBRE' if med.en_quiebre else 'OPTIMO'
        if med.en_quiebre:
            quiebre_rows.append(idx)
        data.append([
            med.codigo, med.nombre_generico, med.concentracion,
            str(med.stock_total), str(med.stock_minimo), estado
        ])

    table_styles = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1a5276')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTSIZE', (0, 0), (-1, 0), 9),
        ('FONTSIZE', (0, 1), (-1, -1), 8),
        ('ALIGN', (3, 0), (5, -1), 'CENTER'),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8f9fa')]),
    ]
    for row_idx in quiebre_rows:
        table_styles.append(('TEXTCOLOR', (5, row_idx), (5, row_idx), colors.HexColor('#c8102e')))
        table_styles.append(('FONTNAME', (5, row_idx), (5, row_idx), 'Helvetica-Bold'))

    table = Table(data)
    table.setStyle(TableStyle(table_styles))
    elements.append(table)

    doc.build(elements)
    buffer.seek(0)

    response = HttpResponse(buffer, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="reporte_stock_cesfam_{hoy_cl}.pdf"'
    return response


@rol_requerido(
    'admin', 'quimico',
    motivo='La exportación global de planillas Excel está reservada al Administrador y al Químico Farmacéutico.'
)
def exportar_excel(request):
    """Exportar reporte a Excel (XLSX)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = Workbook()

    # Hoja 1: Medicamentos y Stock
    ws = wb.active
    ws.title = 'Stock Medicamentos'

    header_fill = PatternFill(start_color='1a5276', end_color='1a5276', fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True, size=10)

    headers = ['Código', 'Medicamento', 'Concentración', 'Forma Farm.', 'Categoría', 'Stock Total', 'Stock Mín.', 'En Quiebre', 'Controlado']
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center')

    for row, med in enumerate(Medicamento.objects.filter(activo=True).select_related('categoria'), 2):
        ws.cell(row=row, column=1, value=_sanitizar_celda_excel(med.codigo))
        ws.cell(row=row, column=2, value=_sanitizar_celda_excel(med.nombre_generico))
        ws.cell(row=row, column=3, value=_sanitizar_celda_excel(med.concentracion))
        ws.cell(row=row, column=4, value=_sanitizar_celda_excel(med.forma_farmaceutica))
        ws.cell(row=row, column=5, value=_sanitizar_celda_excel(med.categoria.nombre))
        ws.cell(row=row, column=6, value=med.stock_total)
        ws.cell(row=row, column=7, value=med.stock_minimo)
        ws.cell(row=row, column=8, value='SÍ' if med.en_quiebre else 'NO')
        ws.cell(row=row, column=9, value='SÍ' if med.es_controlado else 'NO')

    # Hoja 2: Lotes
    ws2 = wb.create_sheet('Lotes')
    headers2 = ['Lote', 'Medicamento', 'Ubicación', 'Cantidad', 'F. Vencimiento', 'Días Restantes', 'Alerta']
    for col, header in enumerate(headers2, 1):
        cell = ws2.cell(row=1, column=col, value=header)
        cell.fill = header_fill
        cell.font = header_font

    for row, lote in enumerate(Lote.objects.filter(activo=True).select_related('medicamento', 'ubicacion').order_by('fecha_vencimiento'), 2):
        ws2.cell(row=row, column=1, value=_sanitizar_celda_excel(lote.numero_lote))
        ws2.cell(row=row, column=2, value=_sanitizar_celda_excel(lote.medicamento.nombre_generico))
        ws2.cell(row=row, column=3, value=_sanitizar_celda_excel(lote.ubicacion.nombre))
        ws2.cell(row=row, column=4, value=lote.cantidad_actual)
        ws2.cell(row=row, column=5, value=lote.fecha_vencimiento.strftime('%d/%m/%Y'))
        ws2.cell(row=row, column=6, value=lote.dias_para_vencer)
        ws2.cell(row=row, column=7, value=_sanitizar_celda_excel(lote.alerta_vencimiento.upper()))

    # Ajustar anchos
    for ws_sheet in [ws, ws2]:
        for col in ws_sheet.columns:
            max_length = max(len(str(cell.value or '')) for cell in col)
            ws_sheet.column_dimensions[col[0].column_letter].width = min(max_length + 4, 40)

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    response = HttpResponse(
        buffer,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="reporte_cesfam_{timezone.localdate()}.xlsx"'
    return response


@rol_requerido(
    'admin', 'quimico',
    motivo='La descarga de evidencia consolidada del taller está reservada al Administrador (Docente) y al Químico Farmacéutico.'
)
def exportar_evidencia_taller(request):
    """Exporta una planilla Excel legible para docentes con la evidencia operativa del taller."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    ROLES_ES = {
        'admin': 'Administrador',
        'quimico': 'Químico Farmacéutico',
        'tecnico': 'Técnico en Farmacia',
        'clinico': 'Personal Clínico',
    }

    wb = Workbook()
    header_fill = PatternFill(start_color='18181B', end_color='18181B', fill_type='solid')
    accent_fill = PatternFill(start_color='C8102E', end_color='C8102E', fill_type='solid')
    sub_fill = PatternFill(start_color='F1F5F9', end_color='F1F5F9', fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True, size=10)
    bold_font = Font(bold=True, size=10)

    def estilizar_cabecera(ws, headers, row_idx=1, fill=header_fill):
        for col, h in enumerate(headers, 1):
            c = ws.cell(row=row_idx, column=col, value=h)
            c.fill = fill
            c.font = header_font
            c.alignment = Alignment(horizontal='center', vertical='center')

    def autoajustar(ws):
        for col in ws.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 12), 48)

    ahora = timezone.localtime(timezone.now())
    escenario = EscenarioSimulacion.objects.filter(activo=True).first()
    dispensaciones = list(
        Dispensacion.objects.select_related(
            'receta', 'receta__paciente', 'usuario_dispensador', 'tercero_autorizado'
        ).order_by('-fecha')[:300]
    )
    controlados = list(
        LibroControlados.objects.select_related(
            'medicamento', 'lote', 'paciente', 'receta', 'quimico_responsable'
        ).order_by('-folio')[:300]
    )
    consumos_carro = list(
        ConsumoCarroClinico.objects.select_related(
            'carro', 'item__medicamento', 'personal_clinico'
        ).order_by('-fecha')[:300]
    )
    from core.views import _filtrar_auditoria_para_rol
    auditoria_qs = _filtrar_auditoria_para_rol(AuditoriaInmutable.objects.all(), request.user.rol)
    auditoria = [
        r for r in auditoria_qs[:400]
        if not r.accion.startswith(('POST /', 'GET /', 'PUT /', 'PATCH /', 'DELETE /'))
    ]

    # Hoja 1: Resumen del Taller
    ws1 = wb.active
    ws1.title = 'Resumen del Taller'
    estilizar_cabecera(ws1, ['Indicador / Dato del Taller', 'Valor'], fill=accent_fill)
    resumen_filas = [
        ('Escenario Activo', escenario.nombre if escenario else 'Operación General CESFAM'),
        ('Fecha y Hora de Descarga', ahora.strftime('%d/%m/%Y %H:%M')),
        ('Responsable de Descarga', f'{request.user.get_full_name() or request.user.username} ({ROLES_ES.get(request.user.rol, request.user.rol)})'),
        ('Dispensaciones Registradas', len(dispensaciones)),
        ('Recetas Registradas en Sistema', Receta.objects.count()),
        ('Asientos en Libro de Controlados', len(controlados)),
        ('Consumos en Carros Clínicos', len(consumos_carro)),
        ('Actividades Clínicas/Operativas Auditadas', len(auditoria)),
    ]
    for idx, (k, v) in enumerate(resumen_filas, 2):
        c1 = ws1.cell(row=idx, column=1, value=_sanitizar_celda_excel(k))
        c1.font = bold_font
        c1.fill = sub_fill
        ws1.cell(row=idx, column=2, value=_sanitizar_celda_excel(v))
    autoajustar(ws1)

    # Hoja 2: Actividad del Taller
    ws2 = wb.create_sheet('Actividad del Taller')
    estilizar_cabecera(ws2, ['Fecha y Hora', 'Usuario', 'Rol', 'Operación Realizada', 'Registro Afectado'])
    for idx, r in enumerate(auditoria, 2):
        ts = timezone.localtime(r.timestamp).strftime('%d/%m/%Y %H:%M')
        ws2.cell(row=idx, column=1, value=ts)
        ws2.cell(row=idx, column=2, value=_sanitizar_celda_excel(r.usuario_username))
        ws2.cell(row=idx, column=3, value=_sanitizar_celda_excel(ROLES_ES.get(r.rol, r.rol)))
        ws2.cell(row=idx, column=4, value=_sanitizar_celda_excel(r.accion))
        ws2.cell(row=idx, column=5, value=_sanitizar_celda_excel(r.entidad_afectada))
    autoajustar(ws2)

    # Hoja 3: Dispensaciones
    ws3 = wb.create_sheet('Dispensaciones')
    estilizar_cabecera(ws3, ['N°', 'Fecha y Hora', 'N° Receta', 'Paciente', 'RUT', 'Dispensado por', 'Retiro Tercero', 'Copago'])
    for idx, d in enumerate(dispensaciones, 2):
        ts = timezone.localtime(d.fecha).strftime('%d/%m/%Y %H:%M')
        tercero = d.tercero_autorizado.nombre_completo if d.retiro_tercero and d.tercero_autorizado else 'Paciente directo'
        ws3.cell(row=idx, column=1, value=d.id)
        ws3.cell(row=idx, column=2, value=ts)
        ws3.cell(row=idx, column=3, value=_sanitizar_celda_excel(d.receta.numero_receta))
        ws3.cell(row=idx, column=4, value=_sanitizar_celda_excel(d.receta.paciente.nombre_completo))
        ws3.cell(row=idx, column=5, value=_sanitizar_celda_excel(d.receta.paciente.rut))
        ws3.cell(row=idx, column=6, value=_sanitizar_celda_excel(d.usuario_dispensador.get_full_name() or d.usuario_dispensador.username))
        ws3.cell(row=idx, column=7, value=_sanitizar_celda_excel(tercero))
        ws3.cell(row=idx, column=8, value=f'${d.copago}')
    autoajustar(ws3)

    # Hoja 4: Controlados y Carros
    ws4 = wb.create_sheet('Controlados y Carros')
    estilizar_cabecera(ws4, ['Folio', 'Fecha', 'Tipo', 'Medicamento', 'Lote', 'Cantidad', 'Saldo Final', 'Paciente / Motivo', 'Q.F. Responsable'])
    fila = 2
    for reg in controlados:
        ts = timezone.localtime(reg.fecha_registro).strftime('%d/%m/%Y %H:%M')
        destino = reg.paciente.nombre_completo if reg.paciente else (reg.observaciones or 'Recepción en bodega')
        ws4.cell(row=fila, column=1, value=reg.folio)
        ws4.cell(row=fila, column=2, value=ts)
        ws4.cell(row=fila, column=3, value=_sanitizar_celda_excel(reg.get_tipo_movimiento_display()))
        ws4.cell(row=fila, column=4, value=_sanitizar_celda_excel(f'{reg.medicamento.nombre_generico} {reg.medicamento.concentracion}'))
        ws4.cell(row=fila, column=5, value=_sanitizar_celda_excel(reg.lote.numero_lote))
        ws4.cell(row=fila, column=6, value=reg.cantidad)
        ws4.cell(row=fila, column=7, value=reg.saldo_posterior)
        ws4.cell(row=fila, column=8, value=_sanitizar_celda_excel(destino))
        ws4.cell(row=fila, column=9, value=_sanitizar_celda_excel(reg.quimico_responsable.get_full_name() or reg.quimico_responsable.username))
        fila += 1

    fila += 2
    estilizar_cabecera(ws4, ['Fecha Consumo', 'Carro Clínico', 'Medicamento / Insumo', 'Cant. Usada', 'Motivo Clínico', 'Registrado por'], row_idx=fila, fill=accent_fill)
    fila += 1
    for c in consumos_carro:
        ts = timezone.localtime(c.fecha).strftime('%d/%m/%Y %H:%M')
        ws4.cell(row=fila, column=1, value=ts)
        ws4.cell(row=fila, column=2, value=_sanitizar_celda_excel(c.carro.nombre))
        ws4.cell(row=fila, column=3, value=_sanitizar_celda_excel(f'{c.item.medicamento.nombre_generico} {c.item.medicamento.concentracion}'))
        ws4.cell(row=fila, column=4, value=c.cantidad_consumida)
        ws4.cell(row=fila, column=5, value=_sanitizar_celda_excel(c.motivo))
        ws4.cell(row=fila, column=6, value=_sanitizar_celda_excel(c.personal_clinico.get_full_name() or c.personal_clinico.username))
        fila += 1
    autoajustar(ws4)

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    response = HttpResponse(
        buffer,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="evidencia_taller_cesfam_{timezone.localdate()}.xlsx"'
    return response


@rol_requerido(
    'admin', 'quimico',
    motivo='Los datos estadísticos de reportes están reservados al Administrador y al Químico Farmacéutico.'
)
def api_dashboard_data(request):
    """API para datos del dashboard en tiempo real."""
    hoy = timezone.localdate()
    hace_7 = hoy - timedelta(days=7)

    # Dispensaciones últimos 7 días
    labels = []
    valores = []
    for i in range(6, -1, -1):
        dia = hoy - timedelta(days=i)
        labels.append(dia.strftime('%d/%m'))
        valores.append(Dispensacion.objects.filter(fecha__date=dia).count())

    # Stock por categoría
    categorias = CategoriaMedicamento.objects.all()
    cat_data = {
        'labels': [c.nombre for c in categorias],
        'values': [sum(m.stock_total for m in c.medicamentos.filter(activo=True)) for c in categorias],
    }

    return JsonResponse({
        'dispensaciones': {'labels': labels, 'values': valores},
        'stock_categorias': cat_data,
        'kpis': {
            'dispensaciones_hoy': Dispensacion.objects.filter(fecha__date=hoy).count(),
            'recetas_pendientes': Receta.objects.filter(estado='pendiente').count(),
            'medicamentos_quiebre': sum(1 for m in Medicamento.objects.filter(activo=True) if m.en_quiebre),
            'lotes_vencidos': Lote.objects.filter(activo=True, en_cuarentena=False, fecha_vencimiento__lte=hoy).count(),
        }
    })
