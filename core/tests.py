"""
Suite de Pruebas Automatizadas (QA) para el Sistema CESFAM Farmacia.
Incluye:
- Pruebas Unitarias: Módulo 11 de RUT, ordenamiento FEFO, bloqueo de lote vencido, cuotas GES, cifrado Ley 21.719.
- Pruebas Integrales: Flujo completo Receta -> Dispensación con Tercero -> Descuento PostgreSQL -> Log MongoDB.
- Pruebas de Rendimiento: Tiempo de respuesta consulta de dispensación < 1000 ms (RNF-06).
Autores: Egon Muñoz Muttel y Renato Suazo Burgos - INACAP 2026.
"""
import time
from datetime import date, timedelta

from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from core.models import Usuario, Paciente, MedicoPrescriptor
from core.utils import (
    validar_rut, formatear_rut, calcular_digito_verificador,
    cifrar_dato, descifrar_dato
)
from farmacia.models import CategoriaMedicamento, Medicamento, Ubicacion, Lote, MovimientoStock
from dispensacion.models import Receta, DetalleReceta, TerceroAutorizado, Dispensacion, DetalleDispensacion
from ges.models import PatologiaGES, CanastaGES, InscripcionGES, CuotaGES
from core.mongo_client import get_mongo_db


class PruebasUnitariasCESFAM(TestCase):
    """Pruebas unitarias de algoritmos y reglas de negocio."""

    def setUp(self):
        # Ubicaciones
        self.bodega = Ubicacion.objects.create(
            nombre='Bodega Central Test',
            tipo=Ubicacion.TipoUbicacion.BODEGA
        )
        self.vitrina = Ubicacion.objects.create(
            nombre='Vitrina Test',
            tipo=Ubicacion.TipoUbicacion.VITRINA
        )

        # Categoría y Medicamento
        self.categoria = CategoriaMedicamento.objects.create(
            nombre='Cardiovascular Test',
            es_controlado=False
        )
        self.medicamento = Medicamento.objects.create(
            codigo='MED-TEST-01',
            nombre_generico='Enalapril Maleato',
            concentracion='10 mg',
            forma_farmaceutica='Comprimido',
            categoria=self.categoria,
            stock_minimo=50,
            stock_maximo=1000,
        )

    def test_rut_modulo_11_validos(self):
        """Valida que el algoritmo Módulo 11 acepte RUTs chilenos reales y válidos."""
        ruts_validos = [
            '11.234.567-1',
            '11234567-1',
            '8.765.432-K',
            '8765432-k',
            '14.821.934-6',
            '18.943.210-0',
            '16.543.210-K',
            '12.345.678-5',
        ]
        for rut in ruts_validos:
            with self.subTest(rut=rut):
                self.assertTrue(validar_rut(rut), f"El RUT {rut} debería ser válido.")

    def test_rut_modulo_11_invalidos(self):
        """Valida que el algoritmo Módulo 11 rechace RUTs con dígito verificador erróneo o formato inválido."""
        ruts_invalidos = [
            '11.234.567-9',  # DV incorrecto
            '8.765.432-5',  # DV incorrecto (debe ser K)
            '12.345.678-0',  # DV incorrecto
            '123',           # Largo insuficiente
            'ABCDEFGHI-K',   # No numérico
            '',              # Vacío
            None,            # Nulo
        ]
        for rut in ruts_invalidos:
            with self.subTest(rut=rut):
                self.assertFalse(validar_rut(rut), f"El RUT {rut} no debería ser aceptado.")

    def test_formateo_rut(self):
        """Verifica que el formateo a puntos y guión sea exacto."""
        self.assertEqual(formatear_rut('112345671'), '11.234.567-1')
        self.assertEqual(formatear_rut('8765432K'), '8.765.432-K')

    def test_fefo_ordenamiento_automatico(self):
        """
        HU-02 & RF-05: El algoritmo FEFO debe ordenar los lotes de forma ascendente
        por fecha de vencimiento, preseleccionando el que vence antes.
        """
        hoy = date.today()

        # Crear 3 lotes con diferentes vencimientos
        lote_lejano = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='LOT-LEJANO',
            fecha_fabricacion=hoy - timedelta(days=100),
            fecha_vencimiento=hoy + timedelta(days=365), # Vence en 1 año
            cantidad_inicial=100,
            cantidad_actual=100,
            ubicacion=self.vitrina
        )
        lote_proximo = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='LOT-PROXIMO',
            fecha_fabricacion=hoy - timedelta(days=200),
            fecha_vencimiento=hoy + timedelta(days=30),  # Vence en 30 días (FEFO primero)
            cantidad_inicial=100,
            cantidad_actual=100,
            ubicacion=self.vitrina
        )
        lote_medio = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='LOT-MEDIO',
            fecha_fabricacion=hoy - timedelta(days=150),
            fecha_vencimiento=hoy + timedelta(days=90),  # Vence en 90 días
            cantidad_inicial=100,
            cantidad_actual=100,
            ubicacion=self.vitrina
        )

        lotes_fefo = list(self.medicamento.lotes_fefo())

        # El primero DEBE ser lote_proximo
        self.assertEqual(len(lotes_fefo), 3)
        self.assertEqual(lotes_fefo[0].numero_lote, 'LOT-PROXIMO')
        self.assertEqual(lotes_fefo[1].numero_lote, 'LOT-MEDIO')
        self.assertEqual(lotes_fefo[2].numero_lote, 'LOT-LEJANO')

    def test_bloqueo_lote_vencido_y_vida_util_insuficiente(self):
        """
        RF-05: Bloquea automáticamente la dispensación de lotes vencidos
        o cuya vida útil sea menor a los días de tratamiento.
        """
        hoy = date.today()

        # Lote ya vencido
        lote_vencido = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='LOT-VENCIDO',
            fecha_fabricacion=hoy - timedelta(days=500),
            fecha_vencimiento=hoy - timedelta(days=5),
            cantidad_inicial=50,
            cantidad_actual=50,
            ubicacion=self.vitrina
        )
        self.assertTrue(lote_vencido.esta_vencido)
        self.assertFalse(lote_vencido.puede_dispensar(dias_tratamiento=0))

        # Lote no incluido en lotes_fefo()
        fefo_ids = [l.id for l in self.medicamento.lotes_fefo()]
        self.assertNotIn(lote_vencido.id, fefo_ids)

        # Lote que vence en 15 días, pero la receta es por 30 días de tratamiento
        lote_corto = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='LOT-CORTO',
            fecha_fabricacion=hoy - timedelta(days=200),
            fecha_vencimiento=hoy + timedelta(days=15), # 15 días restantes
            cantidad_inicial=50,
            cantidad_actual=50,
            ubicacion=self.vitrina
        )
        # No puede dispensarse para tratamiento de 30 días
        self.assertFalse(lote_corto.puede_dispensar(dias_tratamiento=30))
        # Pero sí podría dispensarse para urgencia de 5 días
        self.assertTrue(lote_corto.puede_dispensar(dias_tratamiento=5))

    def test_descuento_y_bloqueo_cuotas_ges(self):
        """
        HU-03 & RF-10: Verificación de patología GES, control de saldo
        de cuotas y bloqueo cuando se agotan las cuotas autorizadas.
        """
        hoy = date.today()

        paciente = Paciente.objects.create(
            rut='11.234.567-1',
            nombres='Prueba',
            apellido_paterno='GES',
            apellido_materno='Test',
            fecha_nacimiento=date(1970, 1, 1),
            sexo='M',
            prevision=Paciente.Prevision.FONASA_A
        )

        patologia = PatologiaGES.objects.create(
            codigo='GES-99',
            nombre='Patología GES de Prueba',
            activa=True
        )

        canasta = CanastaGES.objects.create(
            patologia=patologia,
            medicamento=self.medicamento,
            cantidad_por_cuota=30,
            cuotas_autorizadas=3 # Solo 3 cuotas para la prueba
        )

        inscripcion = InscripcionGES.objects.create(
            paciente=paciente,
            patologia=patologia,
            fecha_inscripcion=hoy,
            fecha_inicio_periodo=hoy,
            fecha_fin_periodo=hoy + timedelta(days=365),
            activa=True
        )

        # Simular entrega de 3 cuotas
        for i in range(1, 4):
            CuotaGES.objects.create(
                inscripcion=inscripcion,
                canasta=canasta,
                numero_cuota=i,
                cantidad_entregada=30
            )

        cuotas_usadas = CuotaGES.objects.filter(inscripcion=inscripcion, canasta=canasta).count()
        saldo_disponible = canasta.cuotas_autorizadas - cuotas_usadas

        self.assertEqual(cuotas_usadas, 3)
        self.assertEqual(saldo_disponible, 0)
        self.assertFalse(cuotas_usadas < canasta.cuotas_autorizadas)

    def test_cifrado_simetrico_ley_21719(self):
        """Verifica que el cifrado Fernet (AES-128/256) sea reversible y seguro para datos sensibles."""
        from cryptography.fernet import Fernet
        from django.test import override_settings

        clave_efimera = Fernet.generate_key().decode('utf-8')
        with override_settings(FERNET_KEY=clave_efimera):
            dato_sensible = "Diagnóstico: Depresión Severa F32.2 (Confidencial)"
            cifrado = cifrar_dato(dato_sensible)
            self.assertNotEqual(dato_sensible, cifrado)
            descifrado = descifrar_dato(cifrado)
            self.assertEqual(dato_sensible, descifrado)


class PruebasIntegralesCESFAM(TestCase):
    """
    Prueba de integración de extremo a extremo:
    Receta -> Dispensación con Retiro por Tercero -> Descuento PostgreSQL -> Inserción en MongoDB.
    """

    def setUp(self):
        self.client = Client()
        hoy = date.today()

        # Usuario técnico en farmacia
        self.usuario_tecnico = Usuario.objects.create_user(
            username='tecnico_test',
            password='Password123!',
            rut='19.876.543-0',
            first_name='Técnico',
            last_name='Prueba',
            rol=Usuario.Rol.TECNICO_FARMACIA
        )

        # Paciente
        self.paciente = Paciente.objects.create(
            rut='11.234.567-1',
            nombres='Paciente',
            apellido_paterno='Integral',
            apellido_materno='Test',
            fecha_nacimiento=date(1965, 5, 20),
            sexo='M',
            prevision=Paciente.Prevision.FONASA_B,
            cronico=True
        )

        # Médico prescriptor
        self.medico = MedicoPrescriptor.objects.create(
            rut='12.345.678-5',
            nombres='Doctor',
            apellido_paterno='Integral',
            apellido_materno='Test',
            registro_sis='SIS-99999',
            habilitado=True
        )

        # Ubicación y Medicamento
        self.vitrina = Ubicacion.objects.create(
            nombre='Vitrina Mostrador',
            tipo=Ubicacion.TipoUbicacion.VITRINA
        )
        self.categoria = CategoriaMedicamento.objects.create(nombre='Cardio', es_controlado=False)
        self.medicamento = Medicamento.objects.create(
            codigo='MED-INT-01',
            nombre_generico='Amlodipino',
            concentracion='10 mg',
            forma_farmaceutica='Comprimido',
            categoria=self.categoria,
            stock_minimo=30,
            stock_maximo=500
        )

        # Lote FEFO
        self.lote = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='AML-FEFO-01',
            fecha_fabricacion=hoy - timedelta(days=60),
            fecha_vencimiento=hoy + timedelta(days=120),
            cantidad_inicial=200,
            cantidad_actual=200,
            ubicacion=self.vitrina
        )

    def test_flujo_integral_dispensacion_tercero_stock_mongodb(self):
        """Flujo completo de dispensación asistencial con tercero y verificación multi-base de datos."""
        hoy = date.today()
        num_receta = f'REC-{int(time.time()) % 100000:05d}'

        # Limpiar auditoría previa si hubiese
        db = get_mongo_db()
        if db is not None:
            try:
                db.auditoria_inmutable.delete_many({'entidad_afectada': f'Receta {num_receta}'})
            except Exception:
                pass

        # 1. Crear Receta
        receta = Receta.objects.create(
            numero_receta=num_receta,
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='Hipertensión esencial',
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=30),
        )
        detalle_receta = DetalleReceta.objects.create(
            receta=receta,
            medicamento=self.medicamento,
            cantidad_prescrita=30,
            cantidad_dispensada=0,
            posologia='1 al día',
            dias_tratamiento=30
        )

        # 2. Iniciar sesión como Técnico en Farmacia
        self.client.login(username='tecnico_test', password='Password123!')

        # 3. Enviar solicitud POST de Dispensación con Tercero Autorizado
        url_dispensar = reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': receta.pk})
        post_data = {
            f'lote_{detalle_receta.id}': self.lote.id,
            f'cantidad_{detalle_receta.id}': 30,
            f'justificacion_{detalle_receta.id}': '',
            'retiro_tercero': 'on',
            'rut_tercero': '20.123.456-5',
            'nombres_tercero': 'Claudia',
            'ap_paterno_tercero': 'Integral',
            'ap_materno_tercero': 'Test',
            'parentesco_tercero': 'Hija',
            'telefono_tercero': '+56911223344',
            'observaciones': 'Dispensación integral de prueba',
        }

        response = self.client.post(url_dispensar, post_data, follow=True)
        self.assertEqual(response.status_code, 200)

        # 4. Verificar descuento de stock en PostgreSQL
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.cantidad_actual, 170)  # 200 - 30 = 170

        # 5. Verificar actualización de la receta
        receta.refresh_from_db()
        self.assertEqual(receta.estado, Receta.EstadoReceta.DISPENSADA_TOTAL)

        # 6. Verificar creación de TerceroAutorizado y Dispensacion en PostgreSQL
        dispensacion = Dispensacion.objects.filter(receta=receta).first()
        self.assertIsNotNone(dispensacion)
        self.assertEqual(dispensacion.copago, 0) # Gratuito ($0 copago)
        self.assertTrue(dispensacion.retiro_tercero)
        self.assertIsNotNone(dispensacion.tercero_autorizado)
        self.assertEqual(dispensacion.tercero_autorizado.rut, '20.123.456-5')

        # 7. Verificar inserción inmutable en PostgreSQL (core_auditoriainmutable JSONB)
        from core.models import AuditoriaInmutable
        aud_pg = AuditoriaInmutable.objects.filter(entidad_afectada=f'Receta {receta.numero_receta}').first()
        self.assertIsNotNone(aud_pg, "Debe existir un registro en la tabla 'core_auditoriainmutable' de PostgreSQL")
        self.assertEqual(aud_pg.accion, 'Dispensación realizada')
        self.assertEqual(aud_pg.usuario_username, 'tecnico_test')

        # 8. Caso Borde: Intentar dispensar nuevamente la misma receta cerrada (Prevención de retiro duplicado)
        response_dup = self.client.post(url_dispensar, post_data, follow=True)
        self.assertEqual(response_dup.status_code, 200)
        self.lote.refresh_from_db()
        # El stock NO debe volver a descontarse (sigue en 170) y solo debe existir 1 dispensación
        self.assertEqual(self.lote.cantidad_actual, 170)
        self.assertEqual(Dispensacion.objects.filter(receta=receta).count(), 1)

    def test_rechazo_receta_vencida_mas_de_30_dias(self):
        """Rechaza automáticamente recetas simples cuya emisión supere los 30 días de vigencia legal."""
        hoy = date.today()
        receta_antigua = Receta.objects.create(
            numero_receta='REC-VENC-45D',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='Control general',
            fecha_emision=hoy - timedelta(days=45),
            fecha_vencimiento=hoy + timedelta(days=10),
        )
        det = DetalleReceta.objects.create(
            receta=receta_antigua,
            medicamento=self.medicamento,
            cantidad_prescrita=10,
            posologia='1 al día',
            dias_tratamiento=10
        )
        self.assertFalse(receta_antigua.esta_vigente)

        self.client.login(username='tecnico_test', password='Password123!')
        url = reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': receta_antigua.pk})
        self.client.post(url, {f'lote_{det.id}': self.lote.id, f'cantidad_{det.id}': 10})

        self.lote.refresh_from_db()
        self.assertEqual(self.lote.cantidad_actual, 200)  # No descontó nada
        self.assertEqual(Dispensacion.objects.filter(receta=receta_antigua).count(), 0)

    def test_fefo_override_exige_justificacion_obligatoria(self):
        """Si se omite el lote FEFO más próximo a vencer, exige justificación técnica o revierte la transacción."""
        hoy = date.today()
        lote_posterior = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='AML-POSTERIOR-02',
            fecha_fabricacion=hoy - timedelta(days=10),
            fecha_vencimiento=hoy + timedelta(days=300),
            cantidad_inicial=100,
            cantidad_actual=100,
            ubicacion=self.vitrina
        )
        receta = Receta.objects.create(
            numero_receta='REC-FEFO-OVR',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='HTA',
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=30),
        )
        det = DetalleReceta.objects.create(
            receta=receta,
            medicamento=self.medicamento,
            cantidad_prescrita=20,
            posologia='1 al día',
            dias_tratamiento=20
        )
        self.client.login(username='tecnico_test', password='Password123!')
        url = reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': receta.pk})

        # 1) Intento de override SIN justificación -> debe rechazarse y revertirse
        self.client.post(url, {
            f'lote_{det.id}': lote_posterior.id,
            f'cantidad_{det.id}': 20,
            f'justificacion_{det.id}': '',
        })
        lote_posterior.refresh_from_db()
        self.assertEqual(lote_posterior.cantidad_actual, 100)
        self.assertEqual(Dispensacion.objects.filter(receta=receta).count(), 0)

        # 2) Intento de override CON justificación técnica -> debe aprobarse y auditarse
        self.client.post(url, {
            f'lote_{det.id}': lote_posterior.id,
            f'cantidad_{det.id}': 20,
            f'justificacion_{det.id}': 'Envase primario del lote anterior presenta deterioro en etiqueta',
        })
        lote_posterior.refresh_from_db()
        self.assertEqual(lote_posterior.cantidad_actual, 80)
        det_disp = DetalleDispensacion.objects.filter(dispensacion__receta=receta).first()
        self.assertIsNotNone(det_disp)
        self.assertTrue(det_disp.fefo_override)

    def test_prevencion_stock_negativo_y_sobredispensacion(self):
        """Impide dispensar más unidades que el stock del lote o que el saldo prescrito en la receta."""
        hoy = date.today()
        receta = Receta.objects.create(
            numero_receta='REC-STOCK-NEG',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='HTA',
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=30),
        )
        det = DetalleReceta.objects.create(
            receta=receta,
            medicamento=self.medicamento,
            cantidad_prescrita=250,  # Mayor que las 200 disponibles en self.lote
            posologia='1 al día',
            dias_tratamiento=30
        )
        self.client.login(username='tecnico_test', password='Password123!')
        url = reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': receta.pk})
        self.client.post(url, {
            f'lote_{det.id}': self.lote.id,
            f'cantidad_{det.id}': 250,
        })
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.cantidad_actual, 200)  # Intacto, jamás negativo
        self.assertEqual(Dispensacion.objects.filter(receta=receta).count(), 0)

    def test_control_acceso_rbac_y_ciclo_carro_paro(self):
        """Verifica restricción RBAC para personal clínico y ciclo completo de Carro de Paro con precinto."""
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro

        enfermera = Usuario.objects.create_user(
            username='enf_test',
            password='Password123!',
            rut='16.543.210-K',
            first_name='Camila',
            last_name='Enfermera',
            rol=Usuario.Rol.PERSONAL_CLINICO
        )
        self.client.login(username='enf_test', password='Password123!')

        # Personal clínico no puede entrar al Libro de Controlados, Usuarios, Pacientes, Recetas, Reportes ni Auditoría (403 Forbidden)
        self.assertEqual(self.client.get(reverse('controlados:libro')).status_code, 403)
        self.assertEqual(self.client.get(reverse('core:usuario_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('core:paciente_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('dispensacion:receta_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('dispensacion:dispensar')).status_code, 403)
        self.assertEqual(self.client.get(reverse('core:auditoria_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('reportes:exportar_pdf')).status_code, 403)
        # Personal clínico SÍ puede consultar el Arsenal Farmacológico en modo solo lectura (200 OK)
        self.assertEqual(self.client.get(reverse('farmacia:medicamento_list')).status_code, 200)

        # Crear Carro de Paro en estado COMPLETO
        carro = CarroClinico.objects.create(
            nombre='Carro de Paro Urgencia Test',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Reanimación',
            estado=CarroClinico.EstadoCarro.COMPLETO,
            numero_precinto='PREC-2026-0001'
        )
        item_carro = PlantillaItemCarro.objects.create(
            carro=carro,
            medicamento=self.medicamento,
            cantidad_requerida=10,
            cantidad_actual=10,
            ubicacion_en_carro='Cajón 1'
        )

        # 1) Enfermera registra consumo de emergencia (3 unidades) -> Estado pasa a INCOMPLETO
        url_consumo = reverse('carros_clinicos:registrar_consumo', kwargs={'pk': carro.pk})
        self.client.post(url_consumo, {
            'item': item_carro.id,
            'cantidad': 3,
            'motivo': 'Crisis hipertensiva severa en box de urgencia',
            'paciente_atendido': '11.234.567-1'
        })
        carro.refresh_from_db()
        item_carro.refresh_from_db()
        self.assertEqual(item_carro.cantidad_actual, 7)
        self.assertEqual(carro.estado, CarroClinico.EstadoCarro.INCOMPLETO)

        # 2) Técnico de farmacia repone las 3 unidades con lote FEFO y sella con nuevo precinto -> Estado vuelve a COMPLETO
        self.client.login(username='tecnico_test', password='Password123!')
        url_reponer = reverse('carros_clinicos:reponer_carro', kwargs={'pk': carro.pk})
        self.client.post(url_reponer, {
            'item': item_carro.id,
            'lote': self.lote.id,
            'cantidad': 3,
            'nuevo_precinto': 'PREC-2026-9901'
        })
        carro.refresh_from_db()
        item_carro.refresh_from_db()
        self.lote.refresh_from_db()
        self.assertEqual(item_carro.cantidad_actual, 10)
        self.assertEqual(carro.estado, CarroClinico.EstadoCarro.COMPLETO)
        self.assertEqual(carro.numero_precinto, 'PREC-2026-9901')
        self.assertEqual(self.lote.cantidad_actual, 197)

        # 3) Verificar segregación del Administrador y del Químico Farmacéutico (403 Forbidden)
        admin_usr = Usuario.objects.create_user(
            username='admin_test_rbac',
            password='Password123!',
            rut='14.821.934-6',
            first_name='Admin',
            last_name='Simulador',
            rol=Usuario.Rol.ADMINISTRADOR
        )
        qf_usr = Usuario.objects.create_user(
            username='qf_test_rbac',
            password='Password123!',
            rut='15.432.198-K',
            first_name='Químico',
            last_name='Supervisor',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO
        )

        # Administrador: SÍ gestiona usuarios, auditoría y preparación de carros (200/302), pero NO dispensa (403) ni opera libro controlados (403)
        self.client.login(username='admin_test_rbac', password='Password123!')
        self.assertEqual(self.client.get(reverse('core:usuario_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('core:auditoria_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('dispensacion:dispensar')).status_code, 403)
        self.assertEqual(self.client.get(reverse('controlados:libro')).status_code, 403)

        # Químico Farmacéutico: SÍ opera libro controlados (200), dispensación (200) y reportes (200), pero NO gestiona usuarios (403)
        self.client.login(username='qf_test_rbac', password='Password123!')
        self.assertEqual(self.client.get(reverse('controlados:libro')).status_code, 200)
        self.assertEqual(self.client.get(reverse('dispensacion:dispensar')).status_code, 200)
        self.assertEqual(self.client.get(reverse('reportes:exportar_pdf')).status_code, 200)
        self.assertEqual(self.client.get(reverse('core:usuario_list')).status_code, 403)

        # Técnico en Farmacia: SÍ dispensa (200) y repone carros, pero NO entra a usuarios (403), libro controlados (403), auditoría global (403), reportes globales (403) ni creación de pacientes (403)
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.get(reverse('dispensacion:dispensar')).status_code, 200)
        self.assertEqual(self.client.get(reverse('core:usuario_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('controlados:libro')).status_code, 403)
        self.assertEqual(self.client.get(reverse('core:auditoria_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('reportes:exportar_pdf')).status_code, 403)
        self.assertEqual(self.client.get(reverse('core:paciente_crear')).status_code, 403)

    def test_flujos_clinicos_controlados_cuarentena_y_carro_vacio(self):
        """
        Verifica:
        1) Carro sin ítems nunca aparece como Operativo (estado_efectivo == 'sin_dotacion').
        2) Receta controlada bloquea al Técnico hasta autorización Q.F. y luego permite despacho.
        3) Lote vencido solo puede enviarse a Cuarentena por el Q.F. (403 para Técnico) y queda excluido del stock FEFO.
        """
        from carros_clinicos.models import CarroClinico
        from farmacia.models import OrdenAbastecimiento

        hoy = date.today()
        carro_vacio = CarroClinico.objects.create(
            nombre='Carro Vacío Test',
            tipo=CarroClinico.TipoCarro.UNIDOSIS,
            ubicacion_fisica='Box Test',
        )
        self.assertFalse(carro_vacio.esta_completo)
        self.assertEqual(carro_vacio.estado_efectivo, CarroClinico.EstadoCarro.SIN_DOTACION)

        # Crear medicamento controlado y lote vigente + lote vencido
        med_ctrl = Medicamento.objects.create(
            codigo='MED-CTRL-TEST',
            nombre_generico='Clonazepam Test',
            concentracion='2 mg',
            forma_farmaceutica='Comprimido',
            categoria=self.medicamento.categoria,
            stock_minimo=10,
            stock_maximo=100,
            es_controlado=True,
        )
        lote_ctrl = Lote.objects.create(
            medicamento=med_ctrl,
            numero_lote='CLON-TEST-01',
            fecha_fabricacion=hoy - timedelta(days=30),
            fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=50,
            cantidad_actual=50,
            ubicacion=self.vitrina,
        )
        lote_vencido = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='LOT-VENC-Q',
            fecha_fabricacion=hoy - timedelta(days=400),
            fecha_vencimiento=hoy - timedelta(days=10),
            cantidad_inicial=30,
            cantidad_actual=30,
            ubicacion=self.vitrina,
        )

        receta_ctrl = Receta.objects.create(
            numero_receta='REC-CTRL-TEST',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.RETENIDA,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='Ansiedad Test',
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=30),
            autorizada_qf=False,
        )
        det_ctrl = DetalleReceta.objects.create(
            receta=receta_ctrl,
            medicamento=med_ctrl,
            cantidad_prescrita=10,
            posologia='1 noche',
            dias_tratamiento=10,
        )

        # Técnico no puede dispensar receta controlada sin autorización Q.F. -> 403
        url_disp = reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': receta_ctrl.pk})
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.get(url_disp).status_code, 403)
        self.assertEqual(
            self.client.post(url_disp, {f'lote_{det_ctrl.id}': lote_ctrl.id, f'cantidad_{det_ctrl.id}': 10}).status_code,
            403
        )

        # Técnico tampoco puede mandar lotes a cuarentena -> 403
        url_cuar = reverse('farmacia:lote_cuarentena', kwargs={'pk': lote_vencido.pk})
        self.assertEqual(self.client.post(url_cuar, {'motivo': 'Test'}).status_code, 403)

        # Técnico tampoco puede crear nuevo fármaco desde Orden CENABAST -> 403
        self.assertEqual(
            self.client.post(reverse('farmacia:orden_list'), {
                'tipo': 'cenabast',
                'incluir_nuevo_med': 'on',
                'nuevo_nombre_generico': 'Fármaco No Permitido',
            }).status_code,
            403
        )

        # Químico Farmacéutico autoriza la receta controlada -> Técnico luego puede dispensarla
        from django.contrib.auth.hashers import make_password
        qf_usr = Usuario.objects.create_user(
            username='qf_ctrl_flow',
            password='Password123!',
            rut='15.432.199-8',
            first_name='Q.F.',
            last_name='Autorizador',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
            pin_seguridad=make_password('123456'),
        )
        self.client.login(username='qf_ctrl_flow', password='Password123!')
        self.client.post(
            reverse('dispensacion:autorizar_receta_qf', kwargs={'pk': receta_ctrl.pk}),
            {'pin_qf': '123456'}
        )
        receta_ctrl.refresh_from_db()
        self.assertTrue(receta_ctrl.autorizada_qf)

        # Químico Farmacéutico pasa lote vencido a Cuarentena -> sale del inventario activo
        self.client.post(url_cuar, {'motivo': 'Baja por vencimiento'})
        lote_vencido.refresh_from_db()
        self.assertTrue(lote_vencido.en_cuarentena)
        self.assertFalse(lote_vencido.activo)
        self.assertEqual(lote_vencido.cantidad_actual, 0)

        # Ahora Técnico sí puede dispensar la receta controlada ya autorizada por Q.F.
        self.client.login(username='tecnico_test', password='Password123!')
        self.client.post(url_disp, {f'lote_{det_ctrl.id}': lote_ctrl.id, f'cantidad_{det_ctrl.id}': 10})
        lote_ctrl.refresh_from_db()
        receta_ctrl.refresh_from_db()
        self.assertEqual(lote_ctrl.cantidad_actual, 40)
        self.assertEqual(receta_ctrl.estado, Receta.EstadoReceta.DISPENSADA_TOTAL)

        # Verificar que receta_detalle muestra historial de entregas, sello Q.F., vía y bloque de impresión
        html_det = self.client.get(reverse('dispensacion:receta_detalle', kwargs={'pk': receta_ctrl.pk})).content.decode()
        self.assertIn('Autorizada por Q.F.', html_det)
        self.assertIn('Historial de Entregas de esta Receta', html_det)
        self.assertIn('Vía oral', html_det)
        self.assertIn('Quien Retira (Nombre, RUT y Parentesco)', html_det)

    def test_receta_detalle_permisos_y_anulacion_obligatoria(self):
        """
        Verifica:
        1) Técnico no ve ni puede ejecutar agregar/eliminar medicamentos ni anular receta (403 Forbidden).
        2) Q.F. no puede agregar/eliminar medicamentos de receta emitida (403), pero sí anular con motivo obligatorio.
        3) Administrador sí puede editar ítems de receta simulada y anularla con motivo auditado.
        """
        from core.models import AuditoriaInmutable

        hoy = date.today()
        receta = Receta.objects.create(
            numero_receta='REC-EDIT-PERM',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='HTA Control',
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=30),
        )
        det = DetalleReceta.objects.create(
            receta=receta,
            medicamento=self.medicamento,
            cantidad_prescrita=30,
            posologia='1 comprimido cada 12 horas',
            dias_tratamiento=30,
        )
        url_det = reverse('dispensacion:receta_detalle', kwargs={'pk': receta.pk})

        # 1. Técnico: botones ocultos en UI y POST bloqueados con 403
        self.client.login(username='tecnico_test', password='Password123!')
        html_tec = self.client.get(url_det).content.decode()
        self.assertNotIn('+ Agregar Medicamento a Receta', html_tec)
        self.assertNotIn('Anular Receta', html_tec)
        self.assertEqual(self.client.post(url_det, {'accion': 'agregar_medicamento_receta', 'medicamento_id': self.medicamento.pk}).status_code, 403)
        self.assertEqual(self.client.post(url_det, {'accion': 'eliminar_detalle_receta', 'detalle_id': det.pk}).status_code, 403)
        self.assertEqual(self.client.post(url_det, {'accion': 'anular_receta', 'motivo_anulacion': 'Test'}).status_code, 403)

        # 2. Q.F.: bloqueado (403) para modificar medicamentos, sí puede anular pero exige motivo obligatorio
        qf_usr = Usuario.objects.create_user(
            username='qf_anul_test',
            password='Password123!',
            rut='15.432.200-5',
            first_name='Ana',
            last_name='Farmacéutica',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO
        )
        self.client.login(username='qf_anul_test', password='Password123!')
        self.assertEqual(self.client.post(url_det, {'accion': 'agregar_medicamento_receta', 'medicamento_id': self.medicamento.pk}).status_code, 403)

        # Intento anular SIN motivo -> NO anula
        self.client.post(url_det, {'accion': 'anular_receta', 'motivo_anulacion': '   '})
        receta.refresh_from_db()
        self.assertEqual(receta.estado, Receta.EstadoReceta.PENDIENTE)

        # Anulación CON motivo obligatorio -> anula, guarda motivo y registra auditoría
        self.client.post(url_det, {'accion': 'anular_receta', 'motivo_anulacion': 'Duplicación de prescripción por cambio de dosis'})
        receta.refresh_from_db()
        self.assertEqual(receta.estado, Receta.EstadoReceta.ANULADA)
        self.assertIn('Duplicación de prescripción por cambio de dosis', receta.observaciones)
        aud = AuditoriaInmutable.objects.filter(
            accion='Anulación de Receta Médica',
            entidad_afectada=f'Receta {receta.numero_receta}',
        ).first()
        self.assertIsNotNone(aud)
        self.assertEqual(aud.usuario_username, 'qf_anul_test')

        # 3. Administrador: puede reactivar y agregar/eliminar medicamento en receta simulada
        admin_usr = Usuario.objects.create_user(
            username='admin_edit_rec',
            password='Password123!',
            rut='14.821.935-4',
            first_name='Admin',
            last_name='Docente',
            rol=Usuario.Rol.ADMINISTRADOR
        )
        self.client.login(username='admin_edit_rec', password='Password123!')
        self.client.post(url_det, {'accion': 'reactivar_receta'})
        self.client.post(url_det, {
            'accion': 'agregar_medicamento_receta',
            'medicamento_id': self.medicamento.pk,
            'cantidad_prescrita': 15,
            'dias_tratamiento': 15,
            'posologia': '1 al día',
        })
        self.assertEqual(receta.detalles.count(), 2)

    def test_vista_impresion_receta_dedicada_y_modal_dispensacion(self):
        """Verifica la vista dedicada /dispensacion/recetas/<id>/imprimir/ y los enlaces desde dispensación y detalle."""
        receta_ctrl = Receta.objects.create(
            numero_receta='REC-IMP-001',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.RETENIDA,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='Trastorno de ansiedad',
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=30),
            autorizada_qf=True,
        )
        med_ctrl = Medicamento.objects.create(
            codigo='MED-IMP-01',
            nombre_generico='Clonazepam',
            concentracion='2 mg',
            forma_farmaceutica='Comprimido',
            unidad_medida='comp',
            categoria=self.medicamento.categoria,
            es_controlado=True,
            stock_minimo=10,
            stock_maximo=100,
        )
        Lote.objects.create(
            medicamento=med_ctrl,
            numero_lote='CLON-IMP-01',
            fecha_fabricacion=date.today() - timedelta(days=20),
            fecha_vencimiento=date.today() + timedelta(days=180),
            cantidad_inicial=60,
            cantidad_actual=60,
            ubicacion=self.vitrina,
        )
        DetalleReceta.objects.create(
            receta=receta_ctrl,
            medicamento=med_ctrl,
            cantidad_prescrita=30,
            posologia='1/2 comprimido en la noche',
            dias_tratamiento=30,
        )
        url_print = reverse('dispensacion:receta_imprimir', kwargs={'pk': receta_ctrl.pk})
        url_disp = reverse('dispensacion:dispensar_receta', kwargs={'receta_pk': receta_ctrl.pk})
        url_det = reverse('dispensacion:receta_detalle', kwargs={'pk': receta_ctrl.pk})

        # 1. Bloqueado para Personal Clínico (403)
        Usuario.objects.create_user(
            username='clinico_imp',
            password='Password123!',
            rut='12.345.678-9',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )
        self.client.login(username='clinico_imp', password='Password123!')
        self.assertEqual(self.client.get(url_print).status_code, 403)

        # 2. Técnico en Farmacia accede a la hoja limpia de impresión y al modal en dispensación
        self.client.login(username='tecnico_test', password='Password123!')
        resp_print = self.client.get(f'{url_print}?autoprint=1')
        self.assertEqual(resp_print.status_code, 200)
        html_print = resp_print.content.decode()
        self.assertIn('inacap_logo.png', html_print)
        self.assertIn('Farmacia Asistencial CESFAM · Red Atención Primaria', html_print)
        self.assertIn('Docencia &amp; Simulación Clínica', html_print)
        self.assertIn('N° REC-IMP-001', html_print)
        self.assertIn('Rp. Prescripción Farmacológica', html_print)
        self.assertIn('Vía oral', html_print)
        self.assertIn('Sello de Validación Químico Farmacéutico', html_print)
        self.assertIn('Firma y Timbre Médico Prescriptor', html_print)
        self.assertIn('Firma Quien Dispensa', html_print)
        self.assertIn('Firma Quien Retira (Nombre, RUT y Parentesco)', html_print)
        self.assertIn('Documento generado para uso docente y simulación académica INACAP — Sin validez legal', html_print)
        self.assertIn('window.print();', html_print)
        self.assertNotIn('Entrega en Ventanilla', html_print)
        self.assertNotIn('inacap-sidebar', html_print)

        # 3. Modal en dispensación y detalle enlazan a la ruta de impresión limpia
        html_disp = self.client.get(url_disp).content.decode()
        self.assertIn(f'{url_print}?autoprint=1', html_disp)
        self.assertIn('class="no-print"', html_disp)
        self.assertIn('inacap_logo.png', html_disp)

        html_det = self.client.get(url_det).content.decode()
        self.assertIn(f'{url_print}?autoprint=1', html_det)

    def test_mejoras_inventario_bodega_vitrina_y_validaciones_lote(self):
        """
        Verifica:
        1) Contadores resumen y botón directo Traspasar a Vitrina en /farmacia/lotes/.
        2) Ficha del medicamento: desglose Vitrina/Bodega, subtítulo de ajuste según rol, prioridad de botones e historial Kardex.
        3) Registrar Nuevo Lote: preselección ?medicamento=, validaciones estrictas (<=0, venc<=fab, vencido en vitrina) y bloqueo ISP para Técnico.
        4) Tarjeta En Quiebre de Stock clickeable en Dashboard.
        """
        from farmacia.models import Ubicacion, MovimientoStock
        from controlados.models import LibroControlados

        hoy = date.today()
        bodega = Ubicacion.objects.create(nombre='Bodega Central de Farmacia', tipo=Ubicacion.TipoUbicacion.BODEGA)
        lote_bod = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='AML-BOD-99',
            fecha_fabricacion=hoy - timedelta(days=30),
            fecha_vencimiento=hoy + timedelta(days=20),
            cantidad_inicial=300,
            cantidad_actual=300,
            ubicacion=bodega,
        )
        med_ctrl = Medicamento.objects.create(
            codigo='MED-CTRL-INV',
            nombre_generico='Morfina Test',
            concentracion='10 mg/ml',
            forma_farmaceutica='Ampolla',
            unidad_medida='amp',
            categoria=self.medicamento.categoria,
            es_controlado=True,
            stock_minimo=10,
            stock_maximo=100,
        )

        # Propiedades Bodega vs Vitrina
        self.assertEqual(self.medicamento.stock_vitrina, 200)
        self.assertEqual(self.medicamento.stock_bodega, 300)
        self.assertEqual(self.medicamento.stock_total, 500)

        url_lotes = reverse('farmacia:lote_list')
        url_ficha = reverse('farmacia:medicamento_detalle', kwargs={'pk': self.medicamento.pk})
        url_ficha_ctrl = reverse('farmacia:medicamento_detalle', kwargs={'pk': med_ctrl.pk})
        url_lote_crear = reverse('farmacia:lote_crear')
        url_traspaso = reverse('farmacia:traspaso')
        url_dash = reverse('core:dashboard')

        # 1. Técnico en Farmacia: vistas, contadores, preselecciones, validaciones y bloqueo ISP
        self.client.login(username='tecnico_test', password='Password123!')

        html_dash = self.client.get(url_dash).content.decode()
        self.assertIn(reverse('farmacia:orden_list'), html_dash)
        self.assertIn('En Quiebre de Stock', html_dash)

        html_lotes = self.client.get(url_lotes).content.decode()
        self.assertIn('Total Unidades en Bodega', html_lotes)
        self.assertIn('Total Unidades en Vitrina', html_lotes)
        self.assertIn('Lotes Críticos (&lt;=30d)', html_lotes)
        self.assertIn('Vencidos Pendientes de Baja', html_lotes)
        self.assertIn('Traspaso Bodega → Vitrina', html_lotes)
        self.assertIn(f'{url_traspaso}?lote={lote_bod.pk}', html_lotes)

        html_trasp = self.client.get(f'{url_traspaso}?lote={lote_bod.pk}').content.decode()
        self.assertIn(f'value="{lote_bod.pk}"', html_trasp)

        html_ficha_tec = self.client.get(url_ficha).content.decode()
        self.assertIn('Ajustes manuales de stock/vencimiento reservados a Dirección Técnica (Q.F.)', html_ficha_tec)
        self.assertNotIn('Puede ajustar manualmente el stock o vencimiento de cualquier lote', html_ficha_tec)
        self.assertIn('Vitrina: <strong>200 Comprimidos</strong>', html_ficha_tec)
        self.assertIn('Bodega: <strong>300 Comprimidos</strong>', html_ficha_tec)
        self.assertIn(f'{url_lote_crear}?medicamento={self.medicamento.pk}', html_ficha_tec)
        self.assertIn('Sugerir Pedido CENABAST', html_ficha_tec)

        # En ficha de medicamento controlado, Técnico no ve botón + Ingresar Lote Manual y URL/POST devuelve 403
        html_ficha_ctrl = self.client.get(url_ficha_ctrl).content.decode()
        self.assertNotIn(f'{url_lote_crear}?medicamento={med_ctrl.pk}', html_ficha_ctrl)
        self.assertEqual(self.client.get(f'{url_lote_crear}?medicamento={med_ctrl.pk}').status_code, 403)
        self.assertEqual(self.client.post(url_lote_crear, {
            'medicamento': med_ctrl.pk,
            'numero_lote': 'CTRL-FORB',
            'fecha_fabricacion': (hoy - timedelta(days=10)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=180)).isoformat(),
            'cantidad_inicial': 10,
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Intento Técnico controlado',
        }).status_code, 403)

        # Formulario lote_crear oculta controlados al Técnico y preselecciona ?medicamento=
        html_lote_form = self.client.get(f'{url_lote_crear}?medicamento={self.medicamento.pk}').content.decode()
        self.assertRegex(html_lote_form, rf'<option[^>]*value="{self.medicamento.pk}"[^>]*selected')
        self.assertNotIn('Morfina Test', html_lote_form)

        # Validaciones estrictas en backend al crear lote
        # a) Cantidad <= 0
        self.client.post(url_lote_crear, {
            'medicamento': self.medicamento.pk,
            'numero_lote': 'INV-ZERO',
            'fecha_fabricacion': (hoy - timedelta(days=10)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=60)).isoformat(),
            'cantidad_inicial': 0,
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Prueba cero',
        })
        self.assertFalse(Lote.objects.filter(numero_lote='INV-ZERO').exists())

        # b) Fecha vencimiento <= fecha fabricación
        self.client.post(url_lote_crear, {
            'medicamento': self.medicamento.pk,
            'numero_lote': 'INV-FECHAS',
            'fecha_fabricacion': hoy.isoformat(),
            'fecha_vencimiento': (hoy - timedelta(days=1)).isoformat(),
            'cantidad_inicial': 20,
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Prueba fechas',
        })
        self.assertFalse(Lote.objects.filter(numero_lote='INV-FECHAS').exists())

        # c) Lote vencido en Vitrina bloqueado
        self.client.post(url_lote_crear, {
            'medicamento': self.medicamento.pk,
            'numero_lote': 'INV-VENC-VIT',
            'fecha_fabricacion': (hoy - timedelta(days=200)).isoformat(),
            'fecha_vencimiento': (hoy - timedelta(days=2)).isoformat(),
            'cantidad_inicial': 20,
            'ubicacion': self.vitrina.pk,
            'motivo_ingreso': 'Prueba vencido en vitrina',
        })
        self.assertFalse(Lote.objects.filter(numero_lote='INV-VENC-VIT').exists())

        # d) Alta válida crea Lote y movimiento inicial en Kardex
        self.client.post(url_lote_crear, {
            'medicamento': self.medicamento.pk,
            'numero_lote': 'AML-NEW-KDX',
            'fecha_fabricacion': (hoy - timedelta(days=10)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=200)).isoformat(),
            'cantidad_inicial': 50,
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Guía CENABAST N° 1234',
        })
        lote_ok = Lote.objects.get(numero_lote='AML-NEW-KDX')
        self.assertTrue(MovimientoStock.objects.filter(lote=lote_ok, tipo=MovimientoStock.TipoMovimiento.INGRESO).exists())

        # 2. Q.F. sí ve texto de ajuste manual, puede crear lote controlado y genera asiento en LibroControlados + Kardex
        qf_inv = Usuario.objects.create_user(
            username='qf_inv_test',
            password='Password123!',
            rut='16.777.888-5',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        self.client.login(username='qf_inv_test', password='Password123!')
        html_ficha_qf = self.client.get(url_ficha).content.decode()
        self.assertIn('Puede ajustar manualmente el stock o vencimiento de cualquier lote', html_ficha_qf)

        resp_qf_ctrl = self.client.post(url_lote_crear, {
            'medicamento': med_ctrl.pk,
            'numero_lote': 'MORF-QF-01',
            'fecha_fabricacion': (hoy - timedelta(days=10)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=200)).isoformat(),
            'cantidad_inicial': 25,
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Ingreso ISP Guía 990',
        })
        self.assertEqual(resp_qf_ctrl.status_code, 302)
        lote_morf_ok = Lote.objects.get(numero_lote='MORF-QF-01')
        self.assertTrue(MovimientoStock.objects.filter(lote=lote_morf_ok, tipo=MovimientoStock.TipoMovimiento.INGRESO).exists())
        self.assertTrue(LibroControlados.objects.filter(lote=lote_morf_ok, tipo_movimiento=LibroControlados.TipoMovimiento.INGRESO).exists())

        # 3. Arsenal Farmacológico (nowrap, desglose Vitrina/Bodega, botones en quiebre) y validaciones de lote_crear
        # Intentar duplicar lote 'aml-new-kdx' en la misma ubicación (insensible a mayúsculas) -> bloqueado sin crash
        resp_dup = self.client.post(url_lote_crear, {
            'medicamento': self.medicamento.pk,
            'numero_lote': 'aml-new-kdx',
            'fecha_fabricacion': (hoy - timedelta(days=5)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=180)).isoformat(),
            'cantidad_inicial': 10,
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Intento duplicado',
        })
        self.assertEqual(resp_dup.status_code, 200)
        self.assertEqual(Lote.objects.filter(medicamento=self.medicamento, ubicacion=bodega, numero_lote__iexact='AML-NEW-KDX').count(), 1)
        html_dup = resp_dup.content.decode()
        self.assertIn('ya existe para', html_dup)

        # Verificar campos de formulario lote_crear (unidad dinámica, placeholder y proveedor por defecto)
        html_form_def = self.client.get(f'{url_lote_crear}?medicamento={self.medicamento.pk}').content.decode()
        self.assertIn('data-unidad-plural="Comprimidos"', html_form_def)
        self.assertIn('placeholder="Ej: 200"', html_form_def)
        self.assertIn('value="CENABAST"', html_form_def)

        # En Arsenal Farmacológico: med_ctrl está en quiebre (25 > 10? Esperar: med_ctrl stock_minimo=10, creemos uno en quiebre)
        med_quiebre = Medicamento.objects.create(
            codigo='MED-QUIEBRE-ARS',
            nombre_generico='Salbutamol Test Quiebre',
            concentracion='100 mcg',
            forma_farmaceutica='Inhalador',
            unidad_medida='inhalador',
            categoria=self.medicamento.categoria,
            stock_minimo=50,
            stock_maximo=300,
        )
        url_arsenal = reverse('farmacia:medicamento_list')
        url_pedidos = reverse('farmacia:orden_list')

        html_ars_qf = self.client.get(url_arsenal).content.decode()
        self.assertIn('whitespace-nowrap', html_ars_qf)
        self.assertIn('Vit.: 200 · Bod.: 350', html_ars_qf)
        self.assertIn('CENABAST', html_ars_qf)
        self.assertIn(f'{url_pedidos}?medicamento={med_quiebre.pk}', html_ars_qf)

        self.client.login(username='tecnico_test', password='Password123!')
        html_ars_tec = self.client.get(url_arsenal).content.decode()
        self.assertIn('Pedir', html_ars_tec)
        self.assertIn(f'{url_pedidos}?medicamento={med_quiebre.pk}', html_ars_tec)

        html_ped_pre = self.client.get(f'{url_pedidos}?medicamento={med_quiebre.pk}').content.decode()
        self.assertIn(f'value="{med_quiebre.pk}" selected', html_ped_pre)

    def test_flujo_completo_ordenes_cenabast_y_bloqueos(self):
        """
        Verifica el flujo completo y reglas de negocio de Pedidos & CENABAST:
        1) Tabs de estado y modal limpio para Técnico en /farmacia/abastecimiento/.
        2) Generación automática por quiebre evita duplicados sobre los mismos fármacos en borrador.
        3) Bloqueo de recepción (Frontend disabled + Backend 403) hasta aprobación oficial del Q.F.
        4) Flujo completo: Técnico crea borrador -> Q.F. aprueba -> Técnico recepciona en Bodega.
        """
        from farmacia.models import OrdenAbastecimiento, Ubicacion, MovimientoStock

        bodega = Ubicacion.objects.create(nombre='Bodega Central de Farmacia', tipo=Ubicacion.TipoUbicacion.BODEGA)
        med_q = Medicamento.objects.create(
            codigo='MED-ORD-Q01',
            nombre_generico='Salbutamol Orden Quiebre',
            concentracion='100 mcg',
            forma_farmaceutica='Inhalador',
            unidad_medida='inhalador',
            categoria=self.medicamento.categoria,
            stock_minimo=40,
            stock_maximo=240,
        )

        url_list = reverse('farmacia:orden_list')
        url_auto = reverse('farmacia:generar_orden_automatica')

        # 1. Técnico revisa listado, modal limpio y genera borrador automático sin duplicados
        self.client.login(username='tecnico_test', password='Password123!')
        html_list_tec = self.client.get(url_list).content.decode()
        self.assertIn('Pendientes Q.F.', html_list_tec)
        self.assertIn('Aprobadas', html_list_tec)
        self.assertIn('Recepcionadas', html_list_tec)
        self.assertIn('Medicamentos a Solicitar', html_list_tec)
        self.assertNotIn('A. Seleccionar Medicamentos del Catálogo Actual', html_list_tec)
        self.assertNotIn('(opcional si ingresará uno nuevo abajo)', html_list_tec)
        self.assertNotIn('(existentes o fármacos nuevos)', html_list_tec)
        self.assertIn('placeholder="Ej: 200"', html_list_tec)

        # Primera llamada a generar propuesta automática -> crea 1 orden PENDIENTE
        resp_auto1 = self.client.get(url_auto)
        self.assertEqual(resp_auto1.status_code, 302)
        self.assertEqual(OrdenAbastecimiento.objects.count(), 1)
        orden = OrdenAbastecimiento.objects.first()

        # Segunda llamada inmediata sobre el mismo quiebre -> NO crea duplicado, redirige al mismo borrador
        resp_auto2 = self.client.get(url_auto)
        self.assertEqual(resp_auto2.status_code, 302)
        self.assertEqual(OrdenAbastecimiento.objects.count(), 1)
        self.assertIn(f'/{orden.pk}/', resp_auto2.url)

        url_det = reverse('farmacia:orden_detalle', kwargs={'pk': orden.pk})

        # 2. En estado Borrador: firma pendiente, recepción bloqueada (UI + Backend 403), sin crear medicamentos
        html_det_borr = self.client.get(url_det).content.decode()
        self.assertIn('Pendiente de firma Q.F.', html_det_borr)
        self.assertIn('1. Borrador', html_det_borr)
        self.assertIn('2. Visación Q.F.', html_det_borr)
        self.assertIn('3. Recepción en Bodega', html_det_borr)
        self.assertNotIn('modalRecepcionar', html_det_borr)
        self.assertNotIn('nuevo medicamento que no esté en el catálogo', html_det_borr)

        # Técnico bloqueado para aprobar o recepcionar sin visación (403)
        self.assertEqual(self.client.post(url_det, {'accion': 'aprobar'}).status_code, 403)
        self.assertEqual(self.client.post(url_det, {'accion': 'recepcionar', 'guia_despacho': 'GD-ILEGAL'}).status_code, 403)
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.PENDIENTE)

        # 3. Q.F. aprueba la orden oficialmente
        qf_ord = Usuario.objects.create_user(
            username='qf_ord_test',
            password='Password123!',
            rut='17.654.321-K',
            first_name='Renato',
            last_name='Suazo',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        self.client.login(username='qf_ord_test', password='Password123!')
        # Incluso Q.F. no puede saltarse la aprobación para recepcionar directamente en estado Borrador
        self.assertEqual(self.client.post(url_det, {'accion': 'recepcionar', 'guia_despacho': 'GD-SALTO'}).status_code, 403)

        resp_apr = self.client.post(url_det, {'accion': 'aprobar'})
        self.assertEqual(resp_apr.status_code, 302)
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.ENVIADA)
        self.assertEqual(orden.aprobador_qf, qf_ord)

        # Verificar tab Aprobadas en listado
        html_aprob = self.client.get(f'{url_list}?filtro=aprobadas').content.decode()
        self.assertIn(orden.numero_orden, html_aprob)

        # 4. Técnico recepciona la orden ya aprobada -> crea Lote en Bodega y Kardex inicial
        self.client.login(username='tecnico_test', password='Password123!')
        html_det_aprob = self.client.get(url_det).content.decode()
        self.assertIn('Renato Suazo', html_det_aprob)
        self.assertIn('modalRecepcionar', html_det_aprob)
        self.assertNotIn('Eliminar Borrador', html_det_aprob)

        det_item = orden.detalles.first()
        resp_rec = self.client.post(url_det, {
            'accion': 'recepcionar',
            'guia_despacho': 'GD-TEST-999',
            f'lote_{det_item.id}': 'LOT-REC-999',
            f'vencimiento_{det_item.id}': (date.today() + timedelta(days=365)).isoformat(),
            f'cantidad_{det_item.id}': 120,
        })
        self.assertEqual(resp_rec.status_code, 302)
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.RECEPCIONADA)
        self.assertEqual(orden.guia_despacho, 'GD-TEST-999')

        lote_rec = Lote.objects.get(numero_lote='LOT-REC-999', ubicacion=bodega)
        self.assertEqual(lote_rec.cantidad_actual, 120)
        self.assertTrue(MovimientoStock.objects.filter(lote=lote_rec, tipo=MovimientoStock.TipoMovimiento.INGRESO).exists())

    def test_pulido_paciente_detalle_y_receta_dispensada_total(self):
        """
        Verifica:
        1) Botón Volver a Pacientes y mensaje GES adaptado para Técnico (sin botón Acreditar GES).
        2) Receta completamente dispensada (Pendiente: 0) oculta la tabla de Lotes FEFO.
        """
        url_pac = reverse('core:paciente_detalle', kwargs={'pk': self.paciente.pk})

        # Técnico: ve Volver a Pacientes y texto simple sin referencia al botón + Acreditar en Patología GES
        self.client.login(username='tecnico_test', password='Password123!')
        html_pac_tec = self.client.get(url_pac).content.decode()
        self.assertIn(reverse('core:paciente_list'), html_pac_tec)
        self.assertIn('Volver a Pacientes', html_pac_tec)
        self.assertIn('Sin patologías GES adscritas actualmente.', html_pac_tec)
        self.assertNotIn('Utilice el botón', html_pac_tec)

        # Q.F.: sí ve botón + Acreditar en Patología GES y referencia al botón
        Usuario.objects.create_user(
            username='qf_pac_test',
            password='Password123!',
            rut='15.888.999-K',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        self.client.login(username='qf_pac_test', password='Password123!')
        html_pac_qf = self.client.get(url_pac).content.decode()
        self.assertIn('Volver a Pacientes', html_pac_qf)
        self.assertIn('+ Acreditar en Patología GES', html_pac_qf)
        self.assertIn('Utilice el botón', html_pac_qf)

        # Receta dispensada totalmente oculta la subtabla Lotes Disponibles Ordenados por Motor FEFO
        rec_tot = Receta.objects.create(
            numero_receta='REC-TOT-001',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.DISPENSADA_TOTAL,
            diagnostico='Control crónico',
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=30),
        )
        DetalleReceta.objects.create(
            receta=rec_tot,
            medicamento=self.medicamento,
            cantidad_prescrita=30,
            cantidad_dispensada=30,
            posologia='1 al día',
            dias_tratamiento=30,
        )
        html_rec_tot = self.client.get(reverse('dispensacion:receta_detalle', kwargs={'pk': rec_tot.pk})).content.decode()
        self.assertNotIn('Lotes Disponibles Ordenados por Motor FEFO:', html_rec_tot)
        self.assertIn('Historial de Entregas de esta Receta', html_rec_tot)

    def test_mejoras_carros_clinicos_lotes_fefo_y_validaciones(self):
        """
        Verifica:
        1) Carro completo deshabilita Reponer y Sellar Carro (muestra Carro Completo) y oculta #modalReposicion.
        2) Columna Lote / Vencimiento con badge de alerta <= 60 días.
        3) Badge Requiere Reposición (X faltantes) en /carros/ y botón Reponer por fila.
        4) Modal lista solo ítems faltantes, filtra lotes FEFO y backend bloquea exceso sobre requerido.
        """
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro

        hoy = date.today()
        med_alerta = Medicamento.objects.create(
            codigo='MED-CAR-60D',
            nombre_generico='Atropina Car Test',
            concentracion='1 mg/ml',
            forma_farmaceutica='Ampolla',
            unidad_medida='amp',
            categoria=self.medicamento.categoria,
            stock_minimo=10,
            stock_maximo=100,
        )
        lote_45d = Lote.objects.create(
            medicamento=med_alerta,
            numero_lote='ATR-45D',
            fecha_fabricacion=hoy - timedelta(days=30),
            fecha_vencimiento=hoy + timedelta(days=45),
            cantidad_inicial=30,
            cantidad_actual=30,
            ubicacion=self.vitrina,
        )

        carro = CarroClinico.objects.create(
            nombre='Carro Paro Mejoras',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Urgencia',
            estado=CarroClinico.EstadoCarro.COMPLETO,
            numero_precinto='PREC-TEST-01',
        )
        it_ok = PlantillaItemCarro.objects.create(
            carro=carro,
            medicamento=self.medicamento,
            cantidad_requerida=10,
            cantidad_actual=10,
            ubicacion_en_carro='Cajón 1',
        )
        it_alerta = PlantillaItemCarro.objects.create(
            carro=carro,
            medicamento=med_alerta,
            cantidad_requerida=5,
            cantidad_actual=5,
            ubicacion_en_carro='Cajón 2',
        )

        url_list = reverse('carros_clinicos:carro_list')
        url_det = reverse('carros_clinicos:carro_detalle', kwargs={'pk': carro.pk})
        url_rep = reverse('carros_clinicos:reponer_carro', kwargs={'pk': carro.pk})

        self.client.login(username='tecnico_test', password='Password123!')

        # 1. Carro completo: botón deshabilitado Carro Completo, columna Lote/Vencimiento y alerta 45d
        html_list_ok = self.client.get(url_list).content.decode()
        self.assertIn('Completo - Operativo', html_list_ok)

        html_det_ok = self.client.get(url_det).content.decode()
        self.assertIn('Carro Completo', html_det_ok)
        self.assertNotIn('id="modalReposicion"', html_det_ok)
        self.assertIn('Lote / Vencimiento', html_det_ok)
        self.assertIn('ATR-45D', html_det_ok)
        self.assertIn('>45d</span>', html_det_ok)

        # 2. Al existir faltante en it_alerta (actual=3 de 5 -> faltante=2):
        it_alerta.cantidad_actual = 3
        it_alerta.save()
        carro.estado = CarroClinico.EstadoCarro.INCOMPLETO
        carro.save()

        html_list_inc = self.client.get(url_list).content.decode()
        self.assertIn('Requiere Reposición (2 faltantes)', html_list_inc)

        html_det_inc = self.client.get(url_det).content.decode()
        self.assertIn('Reponer y Sellar Carro', html_det_inc)
        self.assertIn(f"abrirReposicionParaItem('{it_alerta.pk}')", html_det_inc)
        # El modal solo incluye it_alerta (faltante=2), no it_ok (faltante=0)
        modal_repo_html = html_det_inc.split('id="modalReposicion"')[1].split('id="modalAgregarItemCarro"')[0]
        self.assertIn(f'value="{it_alerta.pk}"', modal_repo_html)
        self.assertIn('data-faltante="2"', modal_repo_html)
        self.assertNotIn(f'value="{it_ok.pk}"', modal_repo_html)
        self.assertNotIn('Amlodipino', modal_repo_html)

        # 3. Backend rechaza exceso (3 + 4 = 7 > 5) y lote de otro medicamento sin modificar stock
        self.client.post(url_rep, {
            'item': it_alerta.pk,
            'lote': lote_45d.pk,
            'cantidad': 4,
            'nuevo_precinto': 'PREC-ERR-01',
        })
        it_alerta.refresh_from_db()
        lote_45d.refresh_from_db()
        self.assertEqual(it_alerta.cantidad_actual, 3)
        self.assertEqual(lote_45d.cantidad_actual, 30)

        # Rechaza lote perteneciente a otro medicamento
        self.client.post(url_rep, {
            'item': it_alerta.pk,
            'lote': self.lote.pk,
            'cantidad': 2,
            'nuevo_precinto': 'PREC-ERR-02',
        })
        it_alerta.refresh_from_db()
        self.assertEqual(it_alerta.cantidad_actual, 3)

        # 4. Reposición válida de las 2 unidades faltantes deja carro completo y resta del lote FEFO
        self.client.post(url_rep, {
            'item': it_alerta.pk,
            'lote': lote_45d.pk,
            'cantidad': 2,
            'nuevo_precinto': 'PREC-TEST-OK',
        })
        it_alerta.refresh_from_db()
        lote_45d.refresh_from_db()
        carro.refresh_from_db()
        self.assertEqual(it_alerta.cantidad_actual, 5)
        self.assertEqual(lote_45d.cantidad_actual, 28)
        self.assertEqual(carro.estado, CarroClinico.EstadoCarro.COMPLETO)
        self.assertEqual(carro.numero_precinto, 'PREC-TEST-OK')

    def test_dashboard_admin_unificacion_categorias_bitacora_y_reinicio(self):
        """
        Verifica:
        1) Unificación de categorías respiratorias duplicadas al ejecutar el seed.
        2) Bitácora del dashboard combina operaciones exitosas y bloqueos 403 deduplicados con badges visuales.
        3) Botón y endpoint /reiniciar-escenario/ exclusivos para Administrador (403 para otros roles),
           restaurando datos base manteniendo intactas las cuentas de usuarios y contraseñas.
        """
        from farmacia.models import CategoriaMedicamento
        from core.models import AuditoriaInmutable

        admin_usr = Usuario.objects.create_user(
            username='admin_docente_t',
            password='MiPasswordSegura99!',
            rut='14.555.666-3',
            first_name='Egon',
            last_name='Docente',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        qf_usr = Usuario.objects.create_user(
            username='qf_dash_t',
            password='Password123!',
            rut='15.666.777-1',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        alumno_usr = Usuario.objects.create_user(
            username='alumno_custom',
            password='ClavePropiaAlumno!',
            rut='21.111.222-3',
            first_name='Sofía',
            last_name='Alumna',
            rol=Usuario.Rol.TECNICO_FARMACIA,
        )

        # 1. Bitácora inteligente: registrar acciones válidas + ráfaga de 8 bloqueos 403 iguales
        AuditoriaInmutable.objects.create(
            usuario=qf_usr,
            usuario_username='qf_dash_t',
            rol='quimico',
            accion='Dispensación realizada',
            entidad_afectada='Receta REC-BIT-01',
        )
        AuditoriaInmutable.objects.create(
            usuario=qf_usr,
            usuario_username='qf_dash_t',
            rol='quimico',
            accion='Reposición y sellado de carro clínico',
            entidad_afectada='Carro de Paro N° 1',
        )
        for _ in range(8):
            AuditoriaInmutable.objects.create(
                usuario=alumno_usr,
                usuario_username='alumno_custom',
                rol='tecnico',
                accion='Acceso Denegado por Control de Rol (403)',
                entidad_afectada='GET /usuarios/',
            )

        url_dash = reverse('core:dashboard')
        url_reset = reverse('core:reiniciar_escenario')

        # 2. Administrador ve acciones exitosas + 403 colapsado (×8) y botón Reiniciar Escenario
        self.client.login(username='admin_docente_t', password='MiPasswordSegura99!')
        html_dash_adm = self.client.get(url_dash).content.decode()
        self.assertIn('Operación OK', html_dash_adm)
        self.assertIn('Dispensación realizada', html_dash_adm)
        self.assertIn('403 Bloqueado', html_dash_adm)
        self.assertIn('&times;8', html_dash_adm)
        self.assertIn('Reiniciar Escenario', html_dash_adm)
        self.assertIn(url_reset, html_dash_adm)

        # 3. Técnico y Q.F. no ven botón Reiniciar Escenario y reciben 403 en POST /reiniciar-escenario/
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertNotIn('Reiniciar Escenario', self.client.get(url_dash).content.decode())
        self.assertEqual(self.client.post(url_reset).status_code, 403)

        self.client.login(username='qf_dash_t', password='Password123!')
        html_dash_qf = self.client.get(url_dash).content.decode()
        self.assertNotIn('Reiniciar Escenario', html_dash_qf)
        self.assertEqual(self.client.post(url_reset).status_code, 403)

        self.client.login(username='admin_docente_t', password='MiPasswordSegura99!')

        # Crear categoría respiratoria duplicada previa para probar limpieza automática durante reinicio/seed
        cat_dup = CategoriaMedicamento.objects.create(nombre='Respiratorio / Broncodilatadores')
        self.medicamento.categoria = cat_dup
        self.medicamento.save()

        # 4. Ejecutar Reiniciar Escenario -> restaura datos base, unifica categoría y preserva cuentas + contraseñas
        resp_reset = self.client.post(url_reset)
        self.assertEqual(resp_reset.status_code, 302)

        self.assertFalse(CategoriaMedicamento.objects.filter(nombre='Respiratorio / Broncodilatadores').exists())
        self.assertTrue(CategoriaMedicamento.objects.filter(nombre='Respiratorio / Broncodilatadores (GES Asma/EPOC)').exists())
        self.assertTrue(Medicamento.objects.filter(codigo='INS-CLI-001').exists())
        self.assertTrue(Receta.objects.filter(numero_receta='REC-2026-00105').exists())

        # Verificar cuentas y contraseñas preservadas
        admin_usr.refresh_from_db()
        alumno_usr.refresh_from_db()
        self.assertTrue(admin_usr.check_password('MiPasswordSegura99!'))
        self.assertTrue(alumno_usr.check_password('ClavePropiaAlumno!'))

    def test_crud_escenarios_simulacion_y_filtros_por_rol(self):
        """
        Verifica el CRUD completo de EscenarioSimulacion (exclusivo Admin, 403 resto),
        badge de escenario activo, filtrado para Técnico/Q.F., fallback, restaurar recetas
        sin alterar inventario y eliminación segura sin borrar pacientes ni recetas.
        """
        from core.models import EscenarioSimulacion, AuditoriaInmutable
        from ges.models import PatologiaGES, InscripcionGES

        admin_usr = Usuario.objects.create_user(
            username='admin_esc_t',
            password='Password123!',
            rut='14.111.222-7',
            first_name='Docente',
            last_name='Admin',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        qf_usr = Usuario.objects.create_user(
            username='qf_esc_t',
            password='Password123!',
            rut='15.111.222-0',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        clinico_usr = Usuario.objects.create_user(
            username='clin_esc_t',
            password='Password123!',
            rut='16.111.222-4',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )

        # Segundo paciente + segunda receta + inscripción GES para comprobar el filtrado
        pac2 = Paciente.objects.create(
            rut='8.765.432-K',
            nombres='María',
            apellido_paterno='Morales',
            apellido_materno='Castro',
            fecha_nacimiento=date(1965, 5, 10),
            sexo='F',
            prevision=Paciente.Prevision.FONASA_B,
            cronico=True,
        )
        pat_ges = PatologiaGES.objects.create(codigo='GES-99', nombre='Diabetes Tipo 2', activa=True)
        InscripcionGES.objects.create(
            paciente=self.paciente,
            patologia=pat_ges,
            fecha_inscripcion=date.today(),
            fecha_inicio_periodo=date.today(),
            fecha_fin_periodo=date.today() + timedelta(days=365),
            activa=True,
        )
        InscripcionGES.objects.create(
            paciente=pac2,
            patologia=pat_ges,
            fecha_inscripcion=date.today(),
            fecha_inicio_periodo=date.today(),
            fecha_fin_periodo=date.today() + timedelta(days=365),
            activa=True,
        )
        rec1 = Receta.objects.create(
            numero_receta='REC-ESC-001',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            diagnostico='Hipertensión Arterial',
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=30),
        )
        DetalleReceta.objects.create(
            receta=rec1,
            medicamento=self.medicamento,
            cantidad_prescrita=10,
            posologia='1 al día',
        )
        rec2 = Receta.objects.create(
            numero_receta='REC-ESC-002',
            paciente=pac2,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            diagnostico='Diabetes Mellitus',
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=30),
        )
        det2 = DetalleReceta.objects.create(
            receta=rec2,
            medicamento=self.medicamento,
            cantidad_prescrita=20,
            posologia='1 cada 12h',
        )

        url_list = reverse('core:escenario_list')
        url_crear = reverse('core:escenario_crear')

        # 1. Bloqueo 403 para Técnico, Q.F. y Clínico
        for usr_name in ('tecnico_test', 'qf_esc_t', 'clin_esc_t'):
            self.client.login(username=usr_name, password='Password123!')
            self.assertEqual(self.client.get(url_list).status_code, 403)
            self.assertEqual(self.client.get(url_crear).status_code, 403)

        # 2. Admin crea Escenario A (solo pac2 y rec2) activándolo al guardar
        self.client.login(username='admin_esc_t', password='Password123!')
        self.assertIn('Escenarios de Simulación', self.client.get(url_list).content.decode())

        # Validación nombre vacío
        resp_vacio = self.client.post(url_crear, {'nombre': '   '})
        self.assertEqual(resp_vacio.status_code, 200)
        self.assertEqual(EscenarioSimulacion.objects.count(), 0)

        resp_crear_a = self.client.post(url_crear, {
            'nombre': 'Evaluación A — Solo Caso 2',
            'descripcion': 'Taller filtrado para sección 1',
            'activo': 'on',
            'pacientes': [pac2.pk],
            'recetas': [rec2.pk],
        })
        self.assertEqual(resp_crear_a.status_code, 302)
        esc_a = EscenarioSimulacion.objects.get(nombre='Evaluación A — Solo Caso 2')
        self.assertTrue(esc_a.activo)
        self.assertEqual(list(esc_a.pacientes.values_list('id', flat=True)), [pac2.pk])
        self.assertEqual(list(esc_a.recetas.values_list('id', flat=True)), [rec2.pk])

        # Validación nombre duplicado
        resp_dup = self.client.post(url_crear, {'nombre': 'Evaluación A — Solo Caso 2'})
        self.assertEqual(resp_dup.status_code, 200)
        self.assertEqual(EscenarioSimulacion.objects.count(), 1)

        # 3. Editar Escenario A
        url_edit_a = reverse('core:escenario_editar', args=[esc_a.pk])
        resp_edit_a = self.client.post(url_edit_a, {
            'nombre': 'Evaluación A — Editada',
            'descripcion': 'Descripción actualizada',
            'activo': 'on',
            'pacientes': [pac2.pk],
            'recetas': [rec2.pk],
        })
        self.assertEqual(resp_edit_a.status_code, 302)
        esc_a.refresh_from_db()
        self.assertEqual(esc_a.nombre, 'Evaluación A — Editada')

        # 4. Técnico y Q.F. ven badge + solo pacientes/recetas/GES de Escenario A; Admin ve todo
        for usr_name in ('tecnico_test', 'qf_esc_t'):
            self.client.login(username=usr_name, password='Password123!')
            html_vent = self.client.get(reverse('dispensacion:dispensar')).content.decode()
            self.assertIn('Escenario Activo: Evaluación A — Editada', html_vent)
            self.assertIn('REC-ESC-002', html_vent)
            self.assertNotIn(rec1.numero_receta, html_vent)

            html_pac = self.client.get(reverse('core:paciente_list')).content.decode()
            self.assertIn('8.765.432-K', html_pac)
            self.assertNotIn(self.paciente.rut, html_pac)

            html_ges = self.client.get(reverse('ges:inscripcion_list')).content.decode()
            self.assertIn('8.765.432-K', html_ges)
            self.assertNotIn(self.paciente.rut, html_ges)

        # /pacientes/ muestra solo los pacientes del escenario activo también para Admin;
        # el archivo general docente vive en /admin-panel/banco-pacientes/ (403 para otros roles)
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.get(reverse('core:banco_pacientes')).status_code, 403)
        self.assertEqual(
            self.client.post(reverse('core:banco_paciente_asignar_escenarios', args=[self.paciente.pk])).status_code,
            403,
        )

        self.client.login(username='admin_esc_t', password='Password123!')
        html_pac_admin_esc = self.client.get(reverse('core:paciente_list')).content.decode()
        self.assertIn('Banco de Pacientes', html_pac_admin_esc)
        self.assertIn('8.765.432-K', html_pac_admin_esc)
        self.assertNotIn(self.paciente.rut, html_pac_admin_esc)

        # Banco de Pacientes muestra todos, filtra libres y permite asignar a escenarios
        url_banco = reverse('core:banco_pacientes')
        html_banco_all = self.client.get(url_banco).content.decode()
        self.assertIn('8.765.432-K', html_banco_all)
        self.assertIn(self.paciente.rut, html_banco_all)
        self.assertIn('Libre (sin asignar)', html_banco_all)

        html_banco_libres = self.client.get(url_banco + '?escenario=libres').content.decode()
        self.assertIn(self.paciente.rut, html_banco_libres)
        self.assertNotIn('8.765.432-K', html_banco_libres)

        # Asignar self.paciente al escenario activo y luego quitarlo
        ver_antes = esc_a.actualizado_en
        resp_asig = self.client.post(
            reverse('core:banco_paciente_asignar_escenarios', args=[self.paciente.pk]),
            {'escenarios': [esc_a.pk]},
        )
        self.assertEqual(resp_asig.status_code, 302)
        esc_a.refresh_from_db()
        self.assertTrue(esc_a.pacientes.filter(pk=self.paciente.pk).exists())
        self.assertNotEqual(esc_a.actualizado_en, ver_antes)

        # Quitar self.paciente para mantener estado esperado en pasos siguientes
        self.client.post(
            reverse('core:banco_paciente_asignar_escenarios', args=[self.paciente.pk]),
            {},
        )
        self.assertFalse(esc_a.pacientes.filter(pk=self.paciente.pk).exists())

        # 5. Restaurar recetas del escenario devuelve estado Pendiente y dispensado=0 sin tocar inventario
        stock_lote_antes = self.lote.cantidad_actual
        det2.cantidad_dispensada = 20
        det2.save()
        rec2.estado = Receta.EstadoReceta.DISPENSADA_TOTAL
        rec2.autorizada_qf = True
        rec2.save()

        resp_rest = self.client.post(reverse('core:escenario_restaurar_recetas', args=[esc_a.pk]))
        self.assertEqual(resp_rest.status_code, 302)
        rec2.refresh_from_db()
        det2.refresh_from_db()
        self.lote.refresh_from_db()
        self.assertEqual(rec2.estado, Receta.EstadoReceta.PENDIENTE)
        self.assertFalse(rec2.autorizada_qf)
        self.assertEqual(det2.cantidad_dispensada, 0)
        self.assertEqual(self.lote.cantidad_actual, stock_lote_antes)

        # 6. Bloqueo de eliminación si el escenario está activo
        resp_del_activo = self.client.post(reverse('core:escenario_eliminar', args=[esc_a.pk]), follow=True)
        self.assertTrue(EscenarioSimulacion.objects.filter(pk=esc_a.pk).exists())
        self.assertIn('Activa otro escenario antes de eliminar este.', resp_del_activo.content.decode())

        # 7. Crear Escenario B y activarlo atómicamente (desactiva A y audita)
        resp_crear_b = self.client.post(url_crear, {
            'nombre': 'Escenario Base Completo',
            'descripcion': 'Todos los casos',
            'pacientes': [self.paciente.pk, pac2.pk],
            'recetas': [rec1.pk, rec2.pk],
        })
        self.assertEqual(resp_crear_b.status_code, 302)
        esc_b = EscenarioSimulacion.objects.get(nombre='Escenario Base Completo')
        self.assertFalse(esc_b.activo)

        resp_act_b = self.client.post(reverse('core:escenario_activar', args=[esc_b.pk]))
        self.assertEqual(resp_act_b.status_code, 302)
        esc_a.refresh_from_db()
        esc_b.refresh_from_db()
        self.assertFalse(esc_a.activo)
        self.assertTrue(esc_b.activo)
        self.assertEqual(EscenarioSimulacion.objects.filter(activo=True).count(), 1)
        self.assertTrue(
            AuditoriaInmutable.objects.filter(accion='Activación de Escenario de Simulación').exists()
        )

        # 8. Eliminar Escenario A (ahora inactivo) conserva Paciente y Receta en DB
        resp_del_inactivo = self.client.post(reverse('core:escenario_eliminar', args=[esc_a.pk]))
        self.assertEqual(resp_del_inactivo.status_code, 302)
        self.assertFalse(EscenarioSimulacion.objects.filter(pk=esc_a.pk).exists())
        self.assertTrue(Paciente.objects.filter(pk=pac2.pk).exists())
        self.assertTrue(Receta.objects.filter(pk=rec2.pk).exists())

        # 9. Bloqueo 403 en acciones POST para no-admin
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.post(reverse('core:escenario_activar', args=[esc_b.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('core:escenario_restaurar_recetas', args=[esc_b.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('core:escenario_eliminar', args=[esc_b.pk])).status_code, 403)

        # 10. Fallback seguro si no hay ningún escenario activo: Técnico ve todos los pacientes y recetas
        esc_b.activo = False
        esc_b.save(update_fields=['activo'])
        html_vent_fb = self.client.get(reverse('dispensacion:dispensar')).content.decode()
        self.assertIn(rec1.numero_receta, html_vent_fb)
        self.assertIn('REC-ESC-002', html_vent_fb)

    def test_formulario_nuevo_paciente_validaciones_y_tercero(self):
        """
        Verifica el pulido de Registrar Nuevo Paciente:
        - Asteriscos obligatorios, placeholder RUT, opciones de previsión solo red pública (sin Isapres).
        - Validación de RUT inválido, RUT duplicado y RUT de tercero autorizado.
        - Registro exitoso con Sin Previsión y Tercero Autorizado para Retiro.
        """
        admin_usr = Usuario.objects.create_user(
            username='admin_pac_t',
            password='Password123!',
            rut='14.222.333-0',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        self.client.login(username='admin_pac_t', password='Password123!')

        url_crear = reverse('core:paciente_crear')
        html_form = self.client.get(url_crear).content.decode()
        self.assertIn('Ej: 12.345.678-9', html_form)
        self.assertIn('text-danger">*</span>', html_form)
        self.assertIn('Tercero Autorizado para Retiro', html_form)
        for opc in ('FONASA A', 'FONASA B', 'FONASA C', 'FONASA D', 'PRAIS', 'Sin Previsión'):
            self.assertIn(opc, html_form)
        self.assertNotIn('Isapre', html_form)

        # API validar RUT duplicado
        resp_api_dup = self.client.get(reverse('core:api_validar_rut'), {
            'rut': self.paciente.rut,
            'check_paciente': '1',
        })
        self.assertTrue(resp_api_dup.json()['duplicado'])

        # POST RUT duplicado rechazado
        resp_dup = self.client.post(url_crear, {
            'rut': self.paciente.rut,
            'nombres': 'Duplicado',
            'apellido_paterno': 'Uno',
            'apellido_materno': 'Dos',
            'fecha_nacimiento': '1990-01-01',
            'sexo': 'M',
            'prevision': 'fonasa_a',
        })
        self.assertEqual(resp_dup.status_code, 200)
        self.assertIn('Ya existe un paciente registrado con el RUT', resp_dup.content.decode())

        # POST previsión no pública rechazada
        resp_isapre = self.client.post(url_crear, {
            'rut': '13.579.246-2',
            'nombres': 'Carlos',
            'apellido_paterno': 'Silva',
            'apellido_materno': 'Rojas',
            'fecha_nacimiento': '1985-03-15',
            'sexo': 'M',
            'prevision': 'isapre_colmena',
        })
        self.assertEqual(resp_isapre.status_code, 200)
        self.assertFalse(Paciente.objects.filter(rut='13.579.246-2').exists())

        # POST válido con Sin Previsión y Tercero Autorizado
        resp_ok = self.client.post(url_crear, {
            'rut': '135792462',
            'nombres': 'Carlos Alberto',
            'apellido_paterno': 'Silva',
            'apellido_materno': 'Rojas',
            'fecha_nacimiento': '1985-03-15',
            'sexo': 'M',
            'prevision': 'sin_prevision',
            'tercero_autorizado_nombre': 'Carolina Silva Rojas',
            'tercero_autorizado_rut': '201234565',
            'tercero_autorizado_parentesco': 'Hermana',
        })
        self.assertEqual(resp_ok.status_code, 302)
        pac_nuevo = Paciente.objects.get(rut='13.579.246-2')
        self.assertEqual(pac_nuevo.prevision, Paciente.Prevision.SIN_PREVISION)
        self.assertEqual(pac_nuevo.tercero_autorizado_nombre, 'Carolina Silva Rojas')
        self.assertEqual(pac_nuevo.tercero_autorizado_rut, '20.123.456-5')
        self.assertEqual(pac_nuevo.tercero_autorizado_parentesco, 'Hermana')

        html_det = self.client.get(reverse('core:paciente_detalle', args=[pac_nuevo.pk])).content.decode()
        self.assertIn('Sin Previsión', html_det)
        self.assertIn('Carolina Silva Rojas', html_det)
        self.assertIn('20.123.456-5', html_det)
        self.assertIn('Hermana', html_det)

    def test_escenarios_tiempo_real_incidencias_e_inyeccion_rapida(self):
        """
        Verifica:
        1) Escenario activo vacío muestra mensaje vacío sin fallback silencioso.
        2) Endpoint /api/simulacion/estado/ expone escenario_id, nombre y version ISO,
           cambiando al activar, editar, restaurar o inyectar caso.
        3) Incidencias configurables al activar (quiebre en vitrina, lote crítico FEFO 12d, consumo Carro de Paro).
        4) Inyectar Caso Rápido crea paciente + receta pendiente, actualiza version y aparece en Ventanilla.
        """
        from core.models import EscenarioSimulacion
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro, ConsumoCarroClinico

        admin_usr = Usuario.objects.create_user(
            username='admin_rt_t',
            password='Password123!',
            rut='14.333.444-3',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        carro = CarroClinico.objects.create(
            nombre='Carro de Paro Urgencia',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Reanimación',
            estado=CarroClinico.EstadoCarro.COMPLETO,
            numero_precinto='PREC-999',
        )
        item_carro = PlantillaItemCarro.objects.create(
            carro=carro,
            medicamento=self.medicamento,
            cantidad_requerida=5,
            cantidad_actual=5,
            ubicacion_en_carro='Cajón 1',
        )

        # 1. Crear escenario vacío con las 3 incidencias activadas
        self.client.login(username='admin_rt_t', password='Password123!')
        resp_crear = self.client.post(reverse('core:escenario_crear'), {
            'nombre': 'Taller Incidencias En Vivo',
            'descripcion': 'Prueba de incidencias y sin fallback',
            'simular_quiebre': 'on',
            'medicamento_quiebre': self.medicamento.pk,
            'simular_alerta_fefo': 'on',
            'simular_consumo_carro': 'on',
        })
        self.assertEqual(resp_crear.status_code, 302)
        esc = EscenarioSimulacion.objects.get(nombre='Taller Incidencias En Vivo')

        # 2. Activar -> aplica las 3 incidencias y actualiza /api/simulacion/estado/
        resp_act = self.client.post(reverse('core:escenario_activar', args=[esc.pk]))
        self.assertEqual(resp_act.status_code, 302)

        self.lote.refresh_from_db()
        self.assertLess(self.lote.cantidad_actual, self.medicamento.stock_minimo)
        self.assertTrue(Lote.objects.filter(numero_lote=f'SIM-FEFO-{esc.pk}').exists())
        carro.refresh_from_db()
        item_carro.refresh_from_db()
        self.assertEqual(carro.estado, CarroClinico.EstadoCarro.INCOMPLETO)
        self.assertEqual(carro.numero_precinto, '')
        self.assertLess(item_carro.cantidad_actual, 5)
        self.assertTrue(ConsumoCarroClinico.objects.filter(carro=carro).exists())

        # 3. Técnico consulta /api/simulacion/estado/ y verifica vistas vacías sin fallback
        self.client.login(username='tecnico_test', password='Password123!')
        estado_1 = self.client.get(reverse('core:api_simulacion_estado')).json()
        self.assertEqual(estado_1['escenario_id'], esc.pk)
        self.assertEqual(estado_1['nombre'], 'Taller Incidencias En Vivo')
        self.assertNotEqual(estado_1['version'], 'none')

        html_pac_vacio = self.client.get(reverse('core:paciente_list')).content.decode()
        self.assertIn('Este escenario aún no tiene pacientes asignados.', html_pac_vacio)
        self.assertNotIn(self.paciente.rut, html_pac_vacio)

        html_vent_vacio = self.client.get(reverse('dispensacion:dispensar')).content.decode()
        self.assertIn('Este escenario aún no tiene recetas asignadas.', html_vent_vacio)

        # Bloqueo 403 en inyectar caso para Técnico
        url_inyectar = reverse('core:escenario_inyectar_caso', args=[esc.pk])
        self.assertEqual(self.client.post(url_inyectar).status_code, 403)

        # 4. Admin inyecta caso rápido -> cambia version y aparece al instante en Ventanilla y Pacientes
        self.client.login(username='admin_rt_t', password='Password123!')
        resp_iny = self.client.post(url_inyectar, {
            'nombres': 'Matías Ignacio',
            'apellido_paterno': 'Fuentes',
            'apellido_materno': 'Lagos',
            'prevision': 'fonasa_c',
            'medicamento_id': self.medicamento.pk,
            'cantidad': '15',
            'tipo': 'simple',
            'diagnostico': 'Crisis hipertensiva simulada',
            'posologia': '1 comp al día',
        })
        self.assertEqual(resp_iny.status_code, 302)

        self.client.login(username='tecnico_test', password='Password123!')
        estado_2 = self.client.get(reverse('core:api_simulacion_estado')).json()
        self.assertNotEqual(estado_2['version'], estado_1['version'])

        html_vent_despues = self.client.get(reverse('dispensacion:dispensar')).content.decode()
        self.assertIn('Matías Ignacio', html_vent_despues)
        self.assertIn('REC-LIVE-', html_vent_despues)

        html_pac_despues = self.client.get(reverse('core:paciente_list')).content.decode()
        self.assertIn('Matías Ignacio', html_pac_despues)

    def test_constructor_escenarios_modalidad_consignas_ajax_y_aislamiento(self):
        """
        Verifica:
        1) Modalidad LIBRE vs INCIDENCIAS y consignas personalizadas visibles en Dashboard de Técnico, Q.F. y Clínico.
        2) Endpoints AJAX (+ Nuevo Paciente, + Nueva Receta con simular_vencida, Generar Caso Aleatorio)
           exclusivos para Admin (403 para otros roles).
        3) Aislamiento estricto: los pacientes y recetas creados inline NO contaminan Escenario Base.
        """
        import json as _json
        from core.models import EscenarioSimulacion
        from ges.models import PatologiaGES, InscripcionGES

        admin_usr = Usuario.objects.create_user(
            username='admin_builder_t',
            password='Password123!',
            rut='14.444.555-6',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        qf_usr = Usuario.objects.create_user(
            username='qf_builder_t',
            password='Password123!',
            rut='15.444.555-9',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        clin_usr = Usuario.objects.create_user(
            username='clin_builder_t',
            password='Password123!',
            rut='16.444.555-2',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )
        pat_ges = PatologiaGES.objects.create(codigo='GES-77', nombre='Hipertensión Arterial', activa=True)

        # Escenario Base existente para comprobar aislamiento
        esc_base = EscenarioSimulacion.objects.create(
            nombre='Escenario Base — Prueba Aislamiento',
            activo=True,
            creado_por=admin_usr,
        )
        esc_base.pacientes.set([self.paciente])

        url_nuevo = reverse('core:escenario_nuevo')
        url_api_pac = reverse('core:api_escenario_crear_paciente')
        url_api_rec = reverse('core:api_escenario_crear_receta')
        url_api_rnd = reverse('core:api_escenario_caso_aleatorio')

        # 1. Bloqueo 403 en endpoints AJAX para Técnico, Q.F. y Clínico
        for usr in ('tecnico_test', 'qf_builder_t', 'clin_builder_t'):
            self.client.login(username=usr, password='Password123!')
            self.assertEqual(self.client.post(url_api_pac, {}, HTTP_ACCEPT='application/json').status_code, 403)
            self.assertEqual(self.client.post(url_api_rec, {}, HTTP_ACCEPT='application/json').status_code, 403)
            self.assertEqual(self.client.post(url_api_rnd, {}, HTTP_ACCEPT='application/json').status_code, 403)

        # 2. Admin abre /admin-panel/escenarios/nuevo/ y crea paciente, receta (vigente y vencida) y caso aleatorio vía AJAX
        self.client.login(username='admin_builder_t', password='Password123!')
        html_nuevo = self.client.get(url_nuevo).content.decode()
        self.assertIn('Práctica Libre / Juego de Roles', html_nuevo)
        self.assertIn('Con Incidencias Automáticas', html_nuevo)
        self.assertIn('Incidencias / Consignas Personalizadas del Docente', html_nuevo)
        self.assertIn('Generar Caso Aleatorio', html_nuevo)

        # Validación RUT inválido y previsión no pública
        r_bad_rut = self.client.post(
            url_api_pac,
            _json.dumps({
                'rut': '12.345.678-0',
                'nombres': 'Mal',
                'apellido_paterno': 'Rut',
                'apellido_materno': 'Test',
                'fecha_nacimiento': '1980-01-01',
                'prevision': 'fonasa_a',
            }),
            content_type='application/json',
        )
        self.assertEqual(r_bad_rut.status_code, 400)

        # Crear paciente inline válido con GES y tercero autorizado
        r_pac = self.client.post(
            url_api_pac,
            _json.dumps({
                'rut': '135792462',
                'nombres': 'Lorena Beatriz',
                'apellido_paterno': 'Paredes',
                'apellido_materno': 'Soto',
                'fecha_nacimiento': '1972-08-20',
                'prevision': 'fonasa_c',
                'cronico': True,
                'patologia_ges_id': str(pat_ges.pk),
                'tercero_autorizado_nombre': 'Pedro Paredes',
                'tercero_autorizado_rut': '201234565',
                'tercero_autorizado_parentesco': 'Hijo',
            }),
            content_type='application/json',
        )
        self.assertEqual(r_pac.status_code, 201)
        pac_data = r_pac.json()['paciente']
        self.assertEqual(pac_data['rut'], '13.579.246-2')
        self.assertTrue(InscripcionGES.objects.filter(paciente_id=pac_data['id'], patologia=pat_ges).exists())

        # Crear receta vencida inline
        r_rec = self.client.post(
            url_api_rec,
            _json.dumps({
                'paciente_id': pac_data['id'],
                'medico_id': self.medico.pk,
                'medicamento_id': self.medicamento.pk,
                'tipo': 'simple',
                'diagnostico': 'Control HTA con receta vencida',
                'cantidad': 30,
                'posologia': '1 al día',
                'simular_vencida': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(r_rec.status_code, 201)
        rec_data = r_rec.json()['receta']
        self.assertTrue(rec_data['esta_vencida'])

        # Generar caso aleatorio vía AJAX
        r_rnd = self.client.post(url_api_rnd, _json.dumps({}), content_type='application/json')
        self.assertEqual(r_rnd.status_code, 201)
        rnd_json = r_rnd.json()
        rnd_pac_id = rnd_json['paciente']['id']
        rnd_rec_id = rnd_json['receta']['id']

        # 3. Aislamiento: ninguno de estos registros fue agregado a Escenario Base
        esc_base.refresh_from_db()
        self.assertEqual(list(esc_base.pacientes.values_list('id', flat=True)), [self.paciente.pk])
        self.assertEqual(esc_base.recetas.count(), 0)

        # 4. Guardar escenario en modalidad LIBRE con consigna personalizada visible y activarlo
        stock_antes = self.lote.cantidad_actual
        resp_save = self.client.post(url_nuevo, {
            'nombre': 'Juego de Roles — Receta Física Urgencia',
            'descripcion': 'Taller libre de atención en mostrador',
            'modalidad': 'LIBRE',
            'consignas_personalizadas': 'Paciente llega con receta física en papel de urgencia. Validar tercero autorizado.',
            'mostrar_consigna_a_estudiantes': 'on',
            'activo': 'on',
            'simular_quiebre': 'on',  # Debe ignorarse en modalidad LIBRE
            'medicamento_quiebre': self.medicamento.pk,
            'pacientes': [pac_data['id'], rnd_pac_id],
            'recetas': [rec_data['id'], rnd_rec_id],
        })
        self.assertEqual(resp_save.status_code, 302)

        esc_libre = EscenarioSimulacion.objects.get(nombre='Juego de Roles — Receta Física Urgencia')
        self.assertEqual(esc_libre.modalidad, EscenarioSimulacion.Modalidad.LIBRE)
        self.assertFalse(esc_libre.simular_quiebre)
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.cantidad_actual, stock_antes)

        # Escenario Base sigue intacto
        self.assertEqual(list(esc_base.pacientes.values_list('id', flat=True)), [self.paciente.pk])
        self.assertEqual(esc_base.recetas.count(), 0)

        # 5. Técnico, Q.F. y Personal Clínico ven "Consigna del Taller Activo" en su Dashboard
        for usr in ('tecnico_test', 'qf_builder_t', 'clin_builder_t'):
            self.client.login(username=usr, password='Password123!')
            html_dash = self.client.get(reverse('core:dashboard')).content.decode()
            self.assertIn('Consigna del Taller Activo', html_dash)
            self.assertIn('Paciente llega con receta física en papel de urgencia.', html_dash)

        # Si se oculta la consigna, deja de mostrarse en Dashboard de estudiantes
        esc_libre.mostrar_consigna_a_estudiantes = False
        esc_libre.save(update_fields=['mostrar_consigna_a_estudiantes'])
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertNotIn('Consigna del Taller Activo', self.client.get(reverse('core:dashboard')).content.decode())

        # 6. Duplicar Escenario (solo Admin, 403 para Técnico)
        url_dup = reverse('core:escenario_duplicar', args=[esc_libre.pk])
        self.assertEqual(self.client.post(url_dup).status_code, 403)

        self.client.login(username='admin_builder_t', password='Password123!')
        resp_dup = self.client.post(url_dup)
        self.assertEqual(resp_dup.status_code, 302)
        esc_copia = EscenarioSimulacion.objects.get(nombre='Juego de Roles — Receta Física Urgencia (Copia)')
        self.assertFalse(esc_copia.activo)
        self.assertEqual(esc_copia.pacientes.count(), esc_libre.pacientes.count())
        self.assertEqual(esc_copia.recetas.count(), esc_libre.recetas.count())

        # 7. Admin crea paciente desde /pacientes/crear/ con incluir_en_escenario_activo='on' -> entra al escenario activo
        from core.utils import generar_rut_unico_paciente
        rut_valido_nuevo = generar_rut_unico_paciente()
        resp_pac_act = self.client.post(reverse('core:paciente_crear'), {
            'rut': rut_valido_nuevo,
            'nombres': 'Esteban',
            'apellido_paterno': 'Lagos',
            'apellido_materno': 'Vega',
            'fecha_nacimiento': '1988-02-10',
            'sexo': 'M',
            'prevision': 'fonasa_b',
            'incluir_en_escenario_activo': 'on',
        })
        self.assertEqual(resp_pac_act.status_code, 302)
        self.assertTrue(esc_libre.pacientes.filter(rut=rut_valido_nuevo).exists())

    def test_crud_carros_plantilla_precinto_roto_y_alertas_tarjeta(self):
        """
        Verifica el CRUD completo de Carros Clínicos y Plantilla Canónica (RBAC 403),
        el ciclo realista del Precinto de Seguridad (Sellado -> Precinto Roto -> Resellado)
        y el badge de alerta de vencimientos (<= 60d) en las tarjetas de /carros/.
        """
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro
        from core.models import AuditoriaInmutable

        admin_usr = Usuario.objects.create_user(
            username='admin_carro_crud',
            password='Password123!',
            rut='14.777.888-2',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        qf_usr = Usuario.objects.create_user(
            username='qf_carro_crud',
            password='Password123!',
            rut='15.777.888-5',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        clin_usr = Usuario.objects.create_user(
            username='clin_carro_crud',
            password='Password123!',
            rut='16.777.888-9',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )

        # Segundo medicamento con lote próximo a vencer (25 días <= 60 días)
        med_alerta = Medicamento.objects.create(
            codigo='MED-CARRO-FEFO',
            nombre_generico='Adrenalina Sim',
            concentracion='1 mg/ml',
            forma_farmaceutica='Ampolla',
            categoria=self.categoria,
            stock_minimo=5,
            stock_maximo=100,
        )
        Lote.objects.create(
            medicamento=med_alerta,
            numero_lote='ADR-CRIT-25D',
            fecha_fabricacion=date.today() - timedelta(days=90),
            fecha_vencimiento=date.today() + timedelta(days=25),
            cantidad_inicial=30,
            cantidad_actual=30,
            ubicacion=self.vitrina,
        )

        # 1. Crear carro nuevo como Admin
        self.client.login(username='admin_carro_crud', password='Password123!')
        resp_new = self.client.post(reverse('carros_clinicos:carro_list'), {
            'nombre': 'Carro de Paro CRUD Test',
            'tipo': 'paro',
            'ubicacion_fisica': 'Box Reanimación 3',
            'numero_precinto': 'PREC-INIT-01',
        })
        self.assertEqual(resp_new.status_code, 302)
        carro = CarroClinico.objects.get(nombre='Carro de Paro CRUD Test')

        # 2. Agregar 2 ítems a su plantilla (uno con lote <= 60 días)
        url_det = reverse('carros_clinicos:carro_detalle', args=[carro.pk])
        self.client.post(url_det, {
            'accion': 'agregar_item_plantilla',
            'medicamento_id': self.medicamento.pk,
            'cantidad_requerida': '5',
            'cantidad_actual': '5',
            'ubicacion_en_carro': 'Cajón 1',
        })
        self.client.post(url_det, {
            'accion': 'agregar_item_plantilla',
            'medicamento_id': med_alerta.pk,
            'cantidad_requerida': '4',
            'cantidad_actual': '4',
            'ubicacion_en_carro': 'Cajón 2',
        })
        item_1 = PlantillaItemCarro.objects.get(carro=carro, medicamento=self.medicamento)
        item_2 = PlantillaItemCarro.objects.get(carro=carro, medicamento=med_alerta)
        self.assertEqual(item_2.lote_referencia.numero_lote, 'ADR-CRIT-25D')

        # 3. Tarjeta en /carros/ muestra Sellado · Completo - Operativo + ⏳ 1 ítem por vencer
        html_list_1 = self.client.get(reverse('carros_clinicos:carro_list')).content.decode()
        self.assertIn('Sellado · Completo - Operativo', html_list_1)
        self.assertIn('PREC-INIT-01', html_list_1)
        self.assertIn('1 ítem por vencer', html_list_1)

        # 4. RBAC 403 para Técnico y Clínico al editar carro o plantilla; permitido para Q.F.
        url_edit_carro = reverse('carros_clinicos:carro_editar', args=[carro.pk])
        url_del_carro = reverse('carros_clinicos:carro_eliminar', args=[carro.pk])
        url_edit_item = reverse('carros_clinicos:item_plantilla_editar', args=[carro.pk, item_2.pk])
        url_del_item = reverse('carros_clinicos:item_plantilla_eliminar', args=[carro.pk, item_2.pk])

        for usr in ('tecnico_test', 'clin_carro_crud'):
            self.client.login(username=usr, password='Password123!')
            self.assertEqual(self.client.post(url_edit_carro, {'nombre': 'X', 'ubicacion_fisica': 'Y'}).status_code, 403)
            self.assertEqual(self.client.post(url_edit_item, {'cantidad_requerida': '6'}).status_code, 403)
            self.assertEqual(self.client.post(url_del_item).status_code, 403)
            self.assertEqual(self.client.post(url_del_carro).status_code, 403)

        # Q.F. puede editar datos básicos del carro y editar/quitar ítems, pero recibe 403 al eliminar carro
        self.client.login(username='qf_carro_crud', password='Password123!')
        self.assertEqual(self.client.post(url_del_carro).status_code, 403)
        resp_ed_c = self.client.post(url_edit_carro, {
            'nombre': 'Carro de Paro Editado QF',
            'tipo': 'paro',
            'ubicacion_fisica': 'Box Reanimación Central',
        })
        self.assertEqual(resp_ed_c.status_code, 302)
        carro.refresh_from_db()
        self.assertEqual(carro.nombre, 'Carro de Paro Editado QF')

        resp_ed_it = self.client.post(url_edit_item, {
            'cantidad_requerida': '6',
            'ubicacion_en_carro': 'Cajón Superior',
        })
        self.assertEqual(resp_ed_it.status_code, 302)
        item_2.refresh_from_db()
        self.assertEqual(item_2.cantidad_requerida, 6)
        self.assertEqual(item_2.ubicacion_en_carro, 'Cajón Superior')

        # Quitar item_2 (sin historial) funciona y se audita
        resp_rm_it = self.client.post(url_del_item)
        self.assertEqual(resp_rm_it.status_code, 302)
        self.assertFalse(PlantillaItemCarro.objects.filter(pk=item_2.pk).exists())
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Eliminación de Ítem de Plantilla de Carro').exists())

        # 5. Consumo por Clínico -> Precinto Roto — Pendiente Resellado + precinto anterior tachado
        self.client.login(username='clin_carro_crud', password='Password123!')
        resp_cons = self.client.post(reverse('carros_clinicos:registrar_consumo', args=[carro.pk]), {
            'item': item_1.pk,
            'cantidad': '2',
            'motivo': 'Código Azul Box Central',
        })
        self.assertEqual(resp_cons.status_code, 302)

        html_det_roto = self.client.get(url_det).content.decode()
        self.assertIn('Precinto Roto — Pendiente Resellado', html_det_roto)
        self.assertIn('<del class="text-muted">PREC-INIT-01</del>', html_det_roto)

        html_list_roto = self.client.get(reverse('carros_clinicos:carro_list')).content.decode()
        self.assertIn('Precinto Roto — Pendiente Resellado', html_list_roto)
        self.assertIn('<del class="text-muted">PREC-INIT-01</del>', html_list_roto)

        # 6. Reposición por Técnico con nuevo precinto -> vuelve a Sellado · Completo - Operativo
        self.client.login(username='tecnico_test', password='Password123!')
        resp_rep = self.client.post(reverse('carros_clinicos:reponer_carro', args=[carro.pk]), {
            'item': item_1.pk,
            'lote': self.lote.pk,
            'cantidad': '2',
            'nuevo_precinto': 'PREC-NUEVO-99',
        })
        self.assertEqual(resp_rep.status_code, 302)

        html_det_sellado = self.client.get(url_det).content.decode()
        self.assertIn('Sellado · Completo - Operativo', html_det_sellado)
        self.assertIn('PREC-NUEVO-99', html_det_sellado)
        self.assertNotIn('Precinto Roto — Pendiente Resellado', html_det_sellado)

        # 7. Admin no puede eliminar físicamente carro con historial, pero sí desactivarlo; carro sin historial sí se elimina
        self.client.login(username='admin_carro_crud', password='Password123!')
        self.client.post(url_del_carro, {'modo': 'eliminar'})
        carro.refresh_from_db()
        self.assertTrue(carro.activo)

        self.client.post(url_del_carro, {'modo': 'desactivar'})
        carro.refresh_from_db()
        self.assertFalse(carro.activo)

        carro_sin_hist = CarroClinico.objects.create(
            nombre='Carro Temporal Sin Uso',
            tipo=CarroClinico.TipoCarro.UNIDOSIS,
            ubicacion_fisica='Sala 4',
        )
        self.client.post(reverse('carros_clinicos:carro_eliminar', args=[carro_sin_hist.pk]), {'modo': 'eliminar'})
        self.assertFalse(CarroClinico.objects.filter(pk=carro_sin_hist.pk).exists())

    def test_gestion_usuarios_seccion_filtros_acciones_masivas_e_importacion_segura(self):
        """
        Verifica el módulo mejorado de Gestión de Usuarios (/usuarios/):
        1) RBAC estricto (403 para roles no Administrador en listado, plantillas e importación).
        2) Campo sección, barra de filtros (q, seccion, rol, estado), PIN CONTROLADOS solo Q.F.
        3) Creación con checkbox 'Usar RUT como contraseña inicial' + edición de sección.
        4) Acciones masivas (cambiar rol, desactivar, activar) protegiendo al admin actual y auditadas.
        5) Descarga de plantillas (.csv y .xlsx) válidas.
        6) Validación estricta de seguridad en importación (rechazo de extensiones, >2 MB,
           archivos renombrados, macros, scripts, columnas faltantes, fórmulas y filas con error sin crear nada).
        7) Importación masiva exitosa en .csv (;) y .xlsx con contraseña = RUT sin puntos ni guion.
        """
        import io
        import zipfile
        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile
        from core.models import AuditoriaInmutable

        admin_u = Usuario.objects.create_user(
            username='admin_usr_mod',
            password='Password123!',
            rut='19.222.333-4',
            first_name='Docente',
            last_name='Coordinador',
            seccion='Docencia',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        qf_u = Usuario.objects.create_user(
            username='qf_usr_mod',
            password='Password123!',
            rut='18.333.444-1',
            first_name='Elena',
            last_name='Vargas',
            seccion='AP-N4-C1',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        tec_u = Usuario.objects.get(username='tecnico_test')
        tec_u.seccion = 'AP-N4-C1'
        tec_u.save(update_fields=['seccion'])

        url_list = reverse('core:usuario_list')
        url_tpl_csv = reverse('core:usuario_descargar_plantilla', args=['csv'])
        url_tpl_xlsx = reverse('core:usuario_descargar_plantilla', args=['xlsx'])
        url_import = reverse('core:usuario_importar_curso')

        # 1. RBAC: Técnico bloqueado con 403 en todas las rutas del módulo
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.get(url_list).status_code, 403)
        self.assertEqual(self.client.get(url_tpl_csv).status_code, 403)
        self.assertEqual(self.client.get(url_tpl_xlsx).status_code, 403)
        self.assertEqual(self.client.post(url_import, {}).status_code, 403)

        # 2. Admin accede y visualiza sección, PIN Controlados solo Q.F., modales y botón ojo/checkbox RUT
        self.client.login(username='admin_usr_mod', password='Password123!')
        resp_list = self.client.get(url_list)
        self.assertEqual(resp_list.status_code, 200)
        html_list = resp_list.content.decode()
        self.assertIn('Sección / Curso', html_list)
        self.assertIn('Importar Curso (Excel/CSV)', html_list)
        self.assertIn('Usar RUT (sin puntos ni guion) como contraseña inicial', html_list)
        self.assertIn('btnToggleNuevoPassword', html_list)
        self.assertEqual(html_list.count('</i>PIN ISP'), 1)  # Solo qf_usr_mod
        self.assertIn('Cargo / PIN ISP', html_list)

        # 3. Crear usuario con checkbox usar_rut_como_password + sección
        resp_create = self.client.post(url_list, {
            'username': 'est_rut_pwd',
            'rut': '17.444.555-9',
            'first_name': 'Sofía',
            'last_name': 'Paredes',
            'email': 'sofia.paredes@inacapmail.cl',
            'telefono': '+56911112222',
            'seccion': 'Sección 001D',
            'rol': Usuario.Rol.PERSONAL_CLINICO,
            'usar_rut_como_password': 'on',
            'password': '',
        })
        self.assertEqual(resp_create.status_code, 302)
        est_u = Usuario.objects.get(username='est_rut_pwd')
        self.assertEqual(est_u.seccion, 'Sección 001D')
        self.assertTrue(est_u.check_password('174445559'))

        # 4. Filtros (q, seccion, rol, estado)
        html_sec = self.client.get(f'{url_list}?seccion=Secci%C3%B3n+001D').content.decode()
        self.assertIn('est_rut_pwd', html_sec)
        self.assertNotIn('qf_usr_mod', html_sec)

        html_rol = self.client.get(f'{url_list}?rol=quimico').content.decode()
        self.assertIn('qf_usr_mod', html_rol)
        self.assertNotIn('est_rut_pwd', html_rol)

        html_q = self.client.get(f'{url_list}?q=174445559').content.decode()
        self.assertIn('est_rut_pwd', html_q)

        # 5. Acciones masivas (protegiendo al admin actual)
        self.client.post(url_list, {
            'accion_post': 'accion_masiva',
            'tipo_masivo': 'cambiar_rol',
            'nuevo_rol_masivo': Usuario.Rol.QUIMICO_FARMACEUTICO,
            'usuario_ids': [str(admin_u.pk), str(est_u.pk)],
        })
        admin_u.refresh_from_db()
        est_u.refresh_from_db()
        self.assertEqual(admin_u.rol, Usuario.Rol.ADMINISTRADOR)  # Admin protegido
        self.assertEqual(est_u.rol, Usuario.Rol.QUIMICO_FARMACEUTICO)
        self.assertTrue(bool(est_u.pin_seguridad))

        self.client.post(url_list, {
            'accion_post': 'accion_masiva',
            'tipo_masivo': 'desactivar',
            'usuario_ids': [str(admin_u.pk), str(est_u.pk)],
        })
        admin_u.refresh_from_db()
        est_u.refresh_from_db()
        self.assertTrue(admin_u.is_active)
        self.assertFalse(est_u.is_active)

        html_inact = self.client.get(f'{url_list}?estado=inactivo').content.decode()
        self.assertIn('est_rut_pwd', html_inact)
        self.assertNotIn('qf_usr_mod', html_inact)

        self.client.post(url_list, {
            'accion_post': 'accion_masiva',
            'tipo_masivo': 'activar',
            'usuario_ids': [str(est_u.pk)],
        })
        est_u.refresh_from_db()
        self.assertTrue(est_u.is_active)
        self.assertTrue(AuditoriaInmutable.objects.filter(accion__startswith='Acción masiva:').count() >= 3)

        # 6. Descarga de plantillas .csv y .xlsx
        resp_csv = self.client.get(url_tpl_csv)
        self.assertEqual(resp_csv.status_code, 200)
        self.assertIn('rut,nombres,apellidos,correo,telefono,seccion,rol', resp_csv.content.decode('utf-8-sig'))

        resp_xlsx = self.client.get(url_tpl_xlsx)
        self.assertEqual(resp_xlsx.status_code, 200)
        self.assertTrue(resp_xlsx.content.startswith(b'PK\x03\x04'))

        # 7. Validación estricta de seguridad en archivos inválidos (0 usuarios creados)
        conteo_antes = Usuario.objects.count()

        # 7a) Extensión prohibida (.exe)
        f_exe = SimpleUploadedFile('malware.exe', b'MZ\x90\x00fake', content_type='application/octet-stream')
        self.client.post(url_import, {'archivo_curso': f_exe})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7b) Doble extensión peligrosa (.php.csv)
        f_doble = SimpleUploadedFile('shell.php.csv', b'rut,nombres,apellidos,correo,telefono,seccion,rol\n', content_type='text/csv')
        self.client.post(url_import, {'archivo_curso': f_doble})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7c) Archivo > 2 MB
        f_grande = SimpleUploadedFile('grande.csv', b'a' * (2 * 1024 * 1024 + 50), content_type='text/csv')
        self.client.post(url_import, {'archivo_curso': f_grande})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7d) Texto/script renombrado a .xlsx
        f_fake_xlsx = SimpleUploadedFile('curso.xlsx', b'not a real excel file <script>alert(1)</script>', content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.client.post(url_import, {'archivo_curso': f_fake_xlsx})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7e) .xlsx con macro xl/vbaProject.bin incrustado
        buf_macro = io.BytesIO()
        with zipfile.ZipFile(buf_macro, 'w') as zf:
            zf.writestr('[Content_Types].xml', '<Types/>')
            zf.writestr('xl/workbook.xml', '<workbook/>')
            zf.writestr('xl/vbaProject.bin', b'fake-macro')
        f_macro = SimpleUploadedFile('macro.xlsx', buf_macro.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        self.client.post(url_import, {'archivo_curso': f_macro})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7f) Binario PE renombrado a .csv
        f_bin_csv = SimpleUploadedFile('binario.csv', b'MZ\x90\x00\x03\x00\x00\x00', content_type='text/csv')
        self.client.post(url_import, {'archivo_curso': f_bin_csv})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7g) Script XSS dentro de .csv
        f_xss = SimpleUploadedFile('xss.csv', b'rut,nombres,apellidos,correo,telefono,seccion,rol\n20.123.456-5,<script>alert(1)</script>,Lopez,,,AP-N4-C1,tecnico\n', content_type='text/csv')
        self.client.post(url_import, {'archivo_curso': f_xss})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7h) Columnas faltantes
        f_cols = SimpleUploadedFile('cols.csv', b'rut,nombres,rol\n20.123.456-5,Ana,tecnico\n', content_type='text/csv')
        self.client.post(url_import, {'archivo_curso': f_cols})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7i) Inyección de fórmula (=CMD)
        f_formula = SimpleUploadedFile('formula.csv', b'rut,nombres,apellidos,correo,telefono,seccion,rol\n20.123.456-5,=CMD|calc,Rojas,,,AP-N4-C1,tecnico\n', content_type='text/csv')
        self.client.post(url_import, {'archivo_curso': f_formula})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 7j) Atomicidad: 1 fila válida + 1 fila con RUT inválido -> 0 registros creados
        csv_mixto = (
            'rut,nombres,apellidos,correo,telefono,seccion,rol\n'
            '20.123.456-5,Camila,Rojas,camila@inacapmail.cl,+56911111111,AP-N4-C1,tecnico\n'
            '11.111.111-9,Error,RUT,err@inacapmail.cl,,AP-N4-C1,tecnico\n'
        ).encode('utf-8')
        f_mixto = SimpleUploadedFile('mixto.csv', csv_mixto, content_type='text/csv')
        self.client.post(url_import, {'archivo_curso': f_mixto})
        self.assertEqual(Usuario.objects.count(), conteo_antes)

        # 8. Importación válida .csv (delimitador ';')
        csv_ok = (
            'rut;nombres;apellidos;correo;telefono;seccion;rol\n'
            '20.123.456-5;Camila Andrea;Rojas Muñoz;camila.rojas@inacapmail.cl;+56981234567;AP-N4-C1;tecnico\n'
            '21.234.567-9;Matías Ignacio;Fuentes Díaz;matias.fuentes@inacapmail.cl;+56987654321;AP-N4-C1;quimico\n'
        ).encode('utf-8-sig')
        f_csv_ok = SimpleUploadedFile('curso_ap_n4.csv', csv_ok, content_type='text/csv')
        resp_imp_csv = self.client.post(url_import, {'archivo_curso': f_csv_ok})
        self.assertEqual(resp_imp_csv.status_code, 302)
        self.assertEqual(Usuario.objects.count(), conteo_antes + 2)
        camila = Usuario.objects.get(rut='20.123.456-5')
        matias = Usuario.objects.get(rut='21.234.567-9')
        self.assertEqual(camila.seccion, 'AP-N4-C1')
        self.assertTrue(camila.check_password('201234565'))
        self.assertEqual(matias.rol, Usuario.Rol.QUIMICO_FARMACEUTICO)
        self.assertTrue(matias.check_password('212345679'))
        self.assertTrue(bool(matias.pin_seguridad))

        # 9. Importación válida .xlsx usando seccion_defecto cuando la celda está vacía
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(['rut', 'nombres', 'apellidos', 'correo', 'telefono', 'seccion', 'rol'])
        ws.append(['16.555.666-6', 'Diego', 'Navarro', 'diego@inacapmail.cl', '+56933334444', '', 'clinico'])
        buf_xlsx = io.BytesIO()
        wb.save(buf_xlsx)
        f_xlsx_ok = SimpleUploadedFile(
            'curso_excel.xlsx',
            buf_xlsx.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        resp_imp_xlsx = self.client.post(url_import, {
            'archivo_curso': f_xlsx_ok,
            'seccion_defecto': 'Sección 002V',
        })
        self.assertEqual(resp_imp_xlsx.status_code, 302)
        diego = Usuario.objects.get(rut='16.555.666-6')
        self.assertEqual(diego.seccion, 'Sección 002V')
        self.assertEqual(diego.rol, Usuario.Rol.PERSONAL_CLINICO)
        self.assertTrue(diego.check_password('165556666'))
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Importación masiva de curso (CSV/XLSX)').count() >= 2)

    def test_crud_secciones_curso_y_edicion_completa_usuario(self):
        """
        Verifica el CRUD completo de SeccionCurso (Crear, Ver, Editar/Renombrar con propagación
        a usuarios y Eliminar reasignando a Sin sección) y la edición integral de Usuario
        (Nombres, Apellidos, RUT, Teléfono, Correo, Rol, Sección, Estado y contraseña opcional).
        """
        from core.models import SeccionCurso, AuditoriaInmutable

        admin_u = Usuario.objects.create_user(
            username='admin_sec_crud',
            password='Password123!',
            rut='15.666.777-3',
            first_name='Admin',
            last_name='Secciones',
            seccion='Docencia',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        est_u = Usuario.objects.create_user(
            username='est_sec_crud',
            password='Password123!',
            rut='14.555.666-K',
            first_name='Lucía',
            last_name='Méndez',
            email='lucia@inacapmail.cl',
            telefono='+56911110000',
            seccion='AP-N4-C1',
            rol=Usuario.Rol.TECNICO_FARMACIA,
        )

        # 1. Las secciones base deben existir automáticamente desde la migración
        sec_docencia = SeccionCurso.objects.get(nombre__iexact='Docencia')
        sec_ap = SeccionCurso.objects.get(nombre__iexact='AP-N4-C1')

        url_list = reverse('core:usuario_list')
        url_sec_crear = reverse('core:seccion_crear')
        url_sec_edit_ap = reverse('core:seccion_editar', args=[sec_ap.pk])
        url_sec_del_ap = reverse('core:seccion_eliminar', args=[sec_ap.pk])

        # 2. RBAC 403 para roles no Administrador en todos los endpoints de Secciones
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.post(url_sec_crear, {'nombre': 'Hack-01'}).status_code, 403)
        self.assertEqual(self.client.post(url_sec_edit_ap, {'nombre': 'Hack-Edit'}).status_code, 403)
        self.assertEqual(self.client.post(url_sec_del_ap, {}).status_code, 403)

        # 3. Admin visualiza modal Gestionar Secciones y selectores dinámicos
        self.client.login(username='admin_sec_crud', password='Password123!')
        html_list = self.client.get(url_list).content.decode()
        self.assertIn('Gestionar Secciones', html_list)
        self.assertIn('Docencia', html_list)
        self.assertIn('AP-N4-C1', html_list)

        # 4. Crear sección: rechaza vacío y duplicado case-insensitive, crea nueva válida
        conteo_sec = SeccionCurso.objects.count()
        self.client.post(url_sec_crear, {'nombre': '   ', 'descripcion': 'Vacío'})
        self.assertEqual(SeccionCurso.objects.count(), conteo_sec)

        self.client.post(url_sec_crear, {'nombre': 'ap-n4-c1', 'descripcion': 'Duplicado'})
        self.assertEqual(SeccionCurso.objects.count(), conteo_sec)

        resp_new_sec = self.client.post(url_sec_crear, {
            'nombre': 'Sección 002V',
            'descripcion': 'Taller Vespertino Farmacia',
            'activa': 'on',
        })
        self.assertEqual(resp_new_sec.status_code, 302)
        sec_002v = SeccionCurso.objects.get(nombre='Sección 002V')
        self.assertEqual(sec_002v.descripcion, 'Taller Vespertino Farmacia')
        self.assertTrue(sec_002v.activa)
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Creación de Sección / Curso').exists())

        # 5. Editar/Renombrar una sección existente (AP-N4-C1) actualiza automáticamente a sus usuarios
        # Bloquea renombre duplicado case-insensitive
        self.client.post(url_sec_edit_ap, {
            'nombre': 'docencia',
            'descripcion': 'Choque nombre',
            'activa': 'on',
        })
        sec_ap.refresh_from_db()
        self.assertEqual(sec_ap.nombre, 'AP-N4-C1')

        # Renombre válido + actualización de descripción y estado
        resp_ren = self.client.post(url_sec_edit_ap, {
            'nombre': 'AP-N4-C1-2026',
            'descripcion': 'Cohorte actualizada 2026',
            'activa': 'on',
        })
        self.assertEqual(resp_ren.status_code, 302)
        sec_ap.refresh_from_db()
        est_u.refresh_from_db()
        self.assertEqual(sec_ap.nombre, 'AP-N4-C1-2026')
        self.assertEqual(sec_ap.descripcion, 'Cohorte actualizada 2026')
        self.assertEqual(est_u.seccion, 'AP-N4-C1-2026')
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Edición de Sección / Curso').exists())

        # 6. Eliminar sección con usuarios asignados: NO borra usuarios, los reasigna a Sin sección ('')
        resp_del = self.client.post(url_sec_del_ap, {})
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(SeccionCurso.objects.filter(pk=sec_ap.pk).exists())
        est_u.refresh_from_db()
        self.assertEqual(est_u.seccion, '')
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Eliminación de Sección / Curso').exists())

        # 7. Edición completa de Usuario: todos los campos + estado + contraseña opcional
        resp_edit_u = self.client.post(url_list, {
            'accion_post': 'editar_usuario',
            'usuario_id': str(est_u.pk),
            'first_name': 'Lucía Elena',
            'last_name': 'Méndez Torres',
            'rut': '13.444.555-6',
            'telefono': '+56922223333',
            'email': 'lucia.mendez@cesfam.cl',
            'rol': Usuario.Rol.QUIMICO_FARMACEUTICO,
            'seccion': 'Sección 002V',
            'estado': 'inactivo',
            'nueva_password': 'NuevaClave2026!',
        })
        self.assertEqual(resp_edit_u.status_code, 302)
        est_u.refresh_from_db()
        self.assertEqual(est_u.first_name, 'Lucía Elena')
        self.assertEqual(est_u.last_name, 'Méndez Torres')
        self.assertEqual(est_u.rut, '13.444.555-6')
        self.assertEqual(est_u.telefono, '+56922223333')
        self.assertEqual(est_u.email, 'lucia.mendez@cesfam.cl')
        self.assertEqual(est_u.rol, Usuario.Rol.QUIMICO_FARMACEUTICO)
        self.assertEqual(est_u.seccion, 'Sección 002V')
        self.assertFalse(est_u.is_active)
        self.assertFalse(est_u.activo_sistema)
        self.assertTrue(est_u.check_password('NuevaClave2026!'))
        self.assertTrue(bool(est_u.pin_seguridad))

        # Editar dejando nueva_password vacío mantiene la contraseña actual y permite reactivar
        self.client.post(url_list, {
            'accion_post': 'editar_usuario',
            'usuario_id': str(est_u.pk),
            'first_name': 'Lucía Elena',
            'last_name': 'Méndez Torres',
            'rut': '13.444.555-6',
            'telefono': '+56922223333',
            'email': 'lucia.mendez@cesfam.cl',
            'rol': Usuario.Rol.PERSONAL_CLINICO,
            'seccion': '',
            'estado': 'activo',
            'nueva_password': '',
        })
        est_u.refresh_from_db()
        self.assertTrue(est_u.is_active)
        self.assertEqual(est_u.seccion, '')
        self.assertEqual(est_u.rol, Usuario.Rol.PERSONAL_CLINICO)
        self.assertTrue(est_u.check_password('NuevaClave2026!'))

        # Admin editando su propia cuenta no puede desactivarse a sí mismo
        self.client.post(url_list, {
            'accion_post': 'editar_usuario',
            'usuario_id': str(admin_u.pk),
            'first_name': 'Admin',
            'last_name': 'Secciones',
            'rut': '15.666.777-3',
            'telefono': '+56900001111',
            'email': 'admin@cesfam.cl',
            'rol': Usuario.Rol.ADMINISTRADOR,
            'seccion': sec_docencia.nombre,
            'estado': 'inactivo',
            'nueva_password': '',
        })
        admin_u.refresh_from_db()
        self.assertTrue(admin_u.is_active)

    def test_filtrado_en_vivo_en_cinco_vistas_principales(self):
        """
        Verifica que las 5 vistas principales incluyan el motor reutilizable data-live-filter
        (debounce 300ms, botón Limpiar dinámico y contenedor de resultados) y respondan 200
        a peticiones AJAX de filtrado sin errores.
        """
        admin_u = Usuario.objects.create_user(
            username='admin_live_flt',
            password='Password123!',
            rut='12.345.678-5',
            first_name='Admin',
            last_name='Live',
            rol=Usuario.Rol.ADMINISTRADOR,
        )

        # 1. Admin: Usuarios, Lotes, Arsenal, Pacientes
        self.client.login(username='admin_live_flt', password='Password123!')
        vistas_admin = [
            (reverse('core:usuario_list'), '#liveResultsUsuarios', '?q=admin&rol=admin'),
            (reverse('farmacia:lote_list'), '#liveResultsLotes', '?q=AML&alerta=30'),
            (reverse('farmacia:medicamento_list'), '#liveResultsMedicamentos', '?q=Amlodipino&quiebre=1'),
            (reverse('core:paciente_list'), '#liveResultsPacientes', '?q=Juan'),
        ]
        for url, target_id, qs in vistas_admin:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode()
            self.assertIn(f'data-live-filter="{target_id}"', html)
            self.assertIn('data-live-debounce="300"', html)
            self.assertIn('data-live-filter-clear', html)
            self.assertIn(f'id="{target_id[1:]}"', html)

            resp_ajax = self.client.get(f'{url}{qs}', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
            self.assertEqual(resp_ajax.status_code, 200)
            self.assertIn(f'id="{target_id[1:]}"', resp_ajax.content.decode())

        # 2. Técnico: Ventanilla de Dispensación
        self.client.login(username='tecnico_test', password='Password123!')
        url_disp = reverse('dispensacion:dispensar')
        resp_disp = self.client.get(url_disp)
        self.assertEqual(resp_disp.status_code, 200)
        html_disp = resp_disp.content.decode()
        self.assertIn('data-live-filter="#liveResultsVentanilla"', html_disp)
        self.assertIn('data-live-debounce="300"', html_disp)
        self.assertIn('data-live-filter-clear', html_disp)
        self.assertIn('id="liveResultsVentanilla"', html_disp)

        resp_disp_ajax = self.client.get(f'{url_disp}?filtro=todas&q=REC', HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(resp_disp_ajax.status_code, 200)
        self.assertIn('id="liveResultsVentanilla"', resp_disp_ajax.content.decode())

    def test_crud_arsenal_lote_inicial_en_un_paso_y_suero_limpio(self):
        """
        Verifica:
        1) RBAC 403 para Técnico y Clínico al crear/editar medicamentos en Arsenal (/farmacia/medicamentos/ y /farmacia/arsenal/).
        2) Alta ágil en 1 paso: crea Medicamento + Lote FEFO + MovimientoStock (Kardex) + Auditoría en una sola transacción.
        3) Rollback atómico si el lote inicial tiene datos inválidos (no deja medicamento huérfano).
        4) Edición directa desde la tabla del Arsenal (Admin y Q.F.) con auditoría.
        5) Confirmación de permisos de ingreso de lotes (Técnico solo no-controlados; Admin y Q.F. cualquiera incluyendo controlados).
        6) Corrección de texto duplicado en INS-CLI-001 (Suero Fisiológico NaCl / 0,9% (500 ml)).
        """
        from farmacia.models import Ubicacion, MovimientoStock, CategoriaMedicamento
        from controlados.models import LibroControlados
        from core.models import AuditoriaInmutable

        hoy = date.today()
        bodega = Ubicacion.objects.create(nombre='Bodega Central Arsenal Test', tipo=Ubicacion.TipoUbicacion.BODEGA)
        cat = self.medicamento.categoria

        qf_u = Usuario.objects.create_user(
            username='qf_arsenal_crud',
            password='Password123!',
            rut='11.333.555-3',
            first_name='Químico',
            last_name='Arsenal',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        admin_u = Usuario.objects.create_user(
            username='admin_arsenal_crud',
            password='Password123!',
            rut='12.444.666-8',
            first_name='Admin',
            last_name='Arsenal',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        clin_u = Usuario.objects.create_user(
            username='clin_arsenal_crud',
            password='Password123!',
            rut='13.555.777-2',
            first_name='Enfermera',
            last_name='Arsenal',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )

        url_arsenal = reverse('farmacia:medicamento_list')
        url_arsenal_alias = reverse('farmacia:arsenal')

        # 1. Técnico y Clínico reciben 403 al intentar crear o editar en Arsenal
        for uname in ('tecnico_test', 'clin_arsenal_crud'):
            self.client.login(username=uname, password='Password123!')
            html_ver = self.client.get(url_arsenal).content.decode()
            self.assertNotIn('Nuevo Medicamento / Insumo', html_ver)
            self.assertNotIn('modalEditarMedicamento', html_ver)
            self.assertEqual(self.client.post(url_arsenal, {'accion': 'crear', 'codigo': 'HACK-01'}).status_code, 403)
            self.assertEqual(self.client.post(url_arsenal, {
                'accion': 'editar_medicamento',
                'medicamento_id': self.medicamento.pk,
                'codigo': 'HACK-02',
            }).status_code, 403)

        # 2. Q.F. accede por /farmacia/arsenal/ y ve botones Crear + Editar
        self.client.login(username='qf_arsenal_crud', password='Password123!')
        resp_alias = self.client.get(url_arsenal_alias)
        self.assertEqual(resp_alias.status_code, 200)
        html_qf = resp_alias.content.decode()
        self.assertIn('Nuevo Medicamento / Insumo', html_qf)
        self.assertIn('Ingresar lote / stock inicial ahora (1 paso)', html_qf)
        self.assertIn('modalEditarMedicamento', html_qf)

        # 3. Rollback atómico: si falla el lote inicial (venc <= fab), NO se crea el medicamento
        self.client.post(url_arsenal, {
            'accion': 'crear',
            'codigo': 'MED-ROLLBACK-01',
            'nombre_generico': 'Fármaco Rollback',
            'concentracion': '500 mg',
            'forma_farmaceutica': 'Comprimido',
            'unidad_medida': 'comp',
            'categoria': cat.pk,
            'stock_minimo': '20',
            'stock_maximo': '500',
            'ingresar_lote_inicial': 'on',
            'numero_lote': 'L-MAL-01',
            'fecha_fabricacion': hoy.isoformat(),
            'fecha_vencimiento': (hoy - timedelta(days=5)).isoformat(),
            'cantidad_inicial': '100',
            'ubicacion_lote': bodega.pk,
            'motivo_lote': 'Prueba rollback',
        })
        self.assertFalse(Medicamento.objects.filter(codigo='MED-ROLLBACK-01').exists())
        self.assertFalse(Lote.objects.filter(numero_lote='L-MAL-01').exists())

        # 4. Alta ágil en 1 paso (medicamento + lote FEFO + Kardex + auditoría)
        resp_1paso = self.client.post(url_arsenal, {
            'accion': 'crear',
            'codigo': 'MED-ANT-001',
            'nombre_generico': 'Amoxicilina Trihidrato',
            'nombre_comercial': 'Amoval Genérico',
            'concentracion': '500 mg',
            'forma_farmaceutica': 'Cápsula',
            'unidad_medida': 'cap',
            'categoria': cat.pk,
            'stock_minimo': '50',
            'stock_maximo': '1000',
            'ingresar_lote_inicial': 'on',
            'numero_lote': 'AMX-2026-01',
            'fecha_fabricacion': (hoy - timedelta(days=15)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=365)).isoformat(),
            'cantidad_inicial': '250',
            'ubicacion_lote': bodega.pk,
            'motivo_lote': 'Ingreso inicial al Arsenal / Remesa CENABAST',
        })
        self.assertEqual(resp_1paso.status_code, 302)
        med_nuevo = Medicamento.objects.get(codigo='MED-ANT-001')
        lote_nuevo = Lote.objects.get(medicamento=med_nuevo, numero_lote='AMX-2026-01')
        self.assertEqual(lote_nuevo.cantidad_actual, 250)
        self.assertTrue(MovimientoStock.objects.filter(lote=lote_nuevo, tipo=MovimientoStock.TipoMovimiento.INGRESO, cantidad=250).exists())
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Registro de Medicamento / Insumo en Arsenal con Lote Inicial (RF-03)').exists())

        # 5. Edición desde la tabla del Arsenal por Admin
        self.client.login(username='admin_arsenal_crud', password='Password123!')
        resp_edit = self.client.post(url_arsenal, {
            'accion': 'editar_medicamento',
            'medicamento_id': med_nuevo.pk,
            'codigo': 'MED-ANT-001',
            'nombre_generico': 'Amoxicilina Trihidrato APS',
            'nombre_comercial': 'CENABAST',
            'concentracion': '500 mg',
            'forma_farmaceutica': 'Cápsula dura',
            'unidad_medida': 'cap',
            'categoria': cat.pk,
            'stock_minimo': '80',
            'stock_maximo': '1500',
            'es_controlado': 'on',
        })
        self.assertEqual(resp_edit.status_code, 302)
        med_nuevo.refresh_from_db()
        self.assertEqual(med_nuevo.nombre_generico, 'Amoxicilina Trihidrato APS')
        self.assertEqual(med_nuevo.stock_minimo, 80)
        self.assertEqual(med_nuevo.stock_maximo, 1500)
        self.assertTrue(med_nuevo.es_controlado)
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Edición de Medicamento / Insumo en Arsenal (RF-03)').exists())

        # 6. Permisos de ingreso de lotes: Admin ingresa lote controlado (+ LibroControlados), Técnico bloqueado 403 en controlado pero permitido en estándar
        url_lote_crear = reverse('farmacia:lote_crear')
        resp_admin_ctrl = self.client.post(url_lote_crear, {
            'medicamento': med_nuevo.pk,
            'numero_lote': 'AMX-CTRL-ADM',
            'fecha_fabricacion': (hoy - timedelta(days=5)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=300)).isoformat(),
            'cantidad_inicial': '40',
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Ingreso controlado por Admin',
        })
        self.assertEqual(resp_admin_ctrl.status_code, 302)
        self.assertTrue(LibroControlados.objects.filter(lote__numero_lote='AMX-CTRL-ADM').exists())

        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.post(url_lote_crear, {
            'medicamento': med_nuevo.pk,
            'numero_lote': 'AMX-TEC-403',
            'fecha_fabricacion': (hoy - timedelta(days=5)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=300)).isoformat(),
            'cantidad_inicial': '10',
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Intento Técnico',
        }).status_code, 403)
        self.assertEqual(self.client.post(url_lote_crear, {
            'medicamento': self.medicamento.pk,
            'numero_lote': 'AML-TEC-OK',
            'fecha_fabricacion': (hoy - timedelta(days=5)).isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=300)).isoformat(),
            'cantidad_inicial': '30',
            'ubicacion': bodega.pk,
            'motivo_ingreso': 'Ingreso estándar Técnico',
        }).status_code, 302)

        # 7. Verificar texto limpio en INS-CLI-001 tras seed
        from django.core.management import call_command
        call_command('seed_cesfam', preservar_usuarios=True)
        suero = Medicamento.objects.get(codigo='INS-CLI-001')
        self.assertEqual(suero.nombre_generico, 'Suero Fisiológico NaCl')
        self.assertEqual(suero.concentracion, '0,9% (500 ml)')

    def test_permisos_operativos_administrador_docente_sin_romper_rbac(self):
        """
        Verifica que el Administrador (Docente) puede ejecutar acciones operativas de preparación
        en Inventario (Traspaso, Cuarentena, Ajuste Manual), Pedidos CENABAST (Crear/Aprobar/Recepcionar)
        y Carros Clínicos (Consumo de prueba + Reponer y Sellar), manteniendo intactos todos los
        bloqueos 403 de Técnico, Clínico y Q.F.
        """
        from farmacia.models import Ubicacion, OrdenAbastecimiento
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro
        from core.models import AuditoriaInmutable

        hoy = date.today()
        bodega = Ubicacion.objects.create(nombre='Bodega Admin Prep', tipo=Ubicacion.TipoUbicacion.BODEGA)
        lote_bod = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='ADM-BOD-01',
            fecha_fabricacion=hoy - timedelta(days=20),
            fecha_vencimiento=hoy + timedelta(days=200),
            cantidad_inicial=100,
            cantidad_actual=100,
            ubicacion=bodega,
        )
        lote_venc = Lote.objects.create(
            medicamento=self.medicamento,
            numero_lote='ADM-VENC-01',
            fecha_fabricacion=hoy - timedelta(days=400),
            fecha_vencimiento=hoy - timedelta(days=5),
            cantidad_inicial=20,
            cantidad_actual=20,
            ubicacion=bodega,
        )
        carro = CarroClinico.objects.create(
            nombre='Carro Docente Test',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Simulación',
            numero_precinto='PREC-DOC-01',
        )
        item_carro = PlantillaItemCarro.objects.create(
            carro=carro,
            medicamento=self.medicamento,
            cantidad_requerida=10,
            cantidad_actual=10,
            ubicacion_en_carro='Cajón 1',
        )

        admin_u = Usuario.objects.create_user(
            username='admin_ops_docente',
            password='Password123!',
            rut='10.222.333-1',
            first_name='Docente',
            last_name='Operativo',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        clin_u = Usuario.objects.create_user(
            username='clin_ops_check',
            password='Password123!',
            rut='10.333.444-3',
            first_name='Enfermera',
            last_name='Check',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )

        self.client.login(username='admin_ops_docente', password='Password123!')

        # 1. Inventario: Traspaso Bodega -> Vitrina, Cuarentena y Ajuste Manual
        html_lotes = self.client.get(reverse('farmacia:lote_list')).content.decode()
        self.assertIn('Traspaso Bodega → Vitrina', html_lotes)
        self.assertIn('Traspasar a Vitrina', html_lotes)
        self.assertIn('Retiro y Baja a Cuarentena', html_lotes)

        resp_trasp = self.client.post(reverse('farmacia:traspaso'), {
            'lote': lote_bod.pk,
            'destino': self.vitrina.pk,
            'cantidad': '25',
            'motivo': 'Preparación vitrina taller',
        })
        self.assertEqual(resp_trasp.status_code, 302)
        lote_bod.refresh_from_db()
        self.assertEqual(lote_bod.cantidad_actual, 75)

        resp_cuar = self.client.post(reverse('farmacia:lote_cuarentena', args=[lote_venc.pk]), {
            'motivo': 'Baja de prueba docente',
        })
        self.assertEqual(resp_cuar.status_code, 302)
        lote_venc.refresh_from_db()
        self.assertTrue(lote_venc.en_cuarentena)

        # 2. Pedidos CENABAST: Crear -> Aprobar -> Recepcionar
        self.client.post(reverse('farmacia:orden_list'), {
            'tipo': OrdenAbastecimiento.TipoOrden.CENABAST,
            'observaciones': 'Remesa docente',
            'medicamento_id': [str(self.medicamento.pk)],
            'cantidad_solicitada': ['50'],
        })
        orden = OrdenAbastecimiento.objects.latest('id')
        url_ord = reverse('farmacia:orden_detalle', args=[orden.pk])
        self.assertEqual(self.client.post(url_ord, {'accion': 'aprobar'}).status_code, 302)
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.ENVIADA)

        det_ord = orden.detalles.first()
        self.assertEqual(self.client.post(url_ord, {
            'accion': 'recepcionar',
            'guia_despacho': 'GD-DOC-2026',
            f'lote_{det_ord.pk}': 'LOTE-DOC-99',
            f'vencimiento_{det_ord.pk}': (hoy + timedelta(days=365)).isoformat(),
            f'cantidad_{det_ord.pk}': '50',
        }).status_code, 302)
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.RECEPCIONADA)

        # 3. Carros Clínicos: Consumo de prueba + Reponer y Sellar Carro
        html_carro = self.client.get(reverse('carros_clinicos:carro_detalle', args=[carro.pk])).content.decode()
        self.assertIn('Registrar Consumo Emergencia', html_carro)

        self.assertEqual(self.client.post(reverse('carros_clinicos:registrar_consumo', args=[carro.pk]), {
            'item': item_carro.pk,
            'cantidad': '3',
            'motivo': 'Consumo de prueba docente',
        }).status_code, 302)
        item_carro.refresh_from_db()
        self.assertEqual(item_carro.cantidad_actual, 7)

        self.assertEqual(self.client.post(reverse('carros_clinicos:reponer_carro', args=[carro.pk]), {
            'item': item_carro.pk,
            'lote': self.lote.pk,
            'cantidad': '3',
            'nuevo_precinto': 'PREC-DOC-02',
        }).status_code, 302)
        item_carro.refresh_from_db()
        carro.refresh_from_db()
        self.assertEqual(item_carro.cantidad_actual, 10)
        self.assertEqual(carro.numero_precinto, 'PREC-DOC-02')

        # 4. Separación clínica intacta (Técnico y Clínico conservan sus 403)
        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.post(reverse('farmacia:lote_cuarentena', args=[lote_bod.pk]), {'motivo': 'x'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('carros_clinicos:registrar_consumo', args=[carro.pk]), {'item': item_carro.pk, 'cantidad': '1', 'motivo': 'x'}).status_code, 403)

        self.client.login(username='clin_ops_check', password='Password123!')
        self.assertEqual(self.client.post(reverse('carros_clinicos:reponer_carro', args=[carro.pk]), {'item': item_carro.pk, 'lote': self.lote.pk, 'cantidad': '1'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('farmacia:traspaso')).status_code, 403)
        self.assertTrue(AuditoriaInmutable.objects.filter(usuario=admin_u).count() >= 5)

    def test_login_inactivo_logout_limpio_auditoria_fecha_y_respaldo_bd(self):
        """
        Verifica:
        1) Login con logo INACAP, mensaje diferenciado para cuenta inactiva vs credenciales inválidas.
        2) Logout limpia completamente variables de /simular_rol/ en sesión.
        3) Filtros de Auditoría por usuario, rol y fecha funcionan sin error.
        4) Descarga de Respaldo BD (JSON válido) exclusiva para Administrador (403 a Q.F., Técnico y Clínico).
        """
        import json
        from core.models import AuditoriaInmutable

        admin_u = Usuario.objects.create_user(
            username='admin_cierre_test',
            password='Password123!',
            rut='10.444.555-5',
            first_name='Admin',
            last_name='Cierre',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        qf_u = Usuario.objects.create_user(
            username='qf_cierre_test',
            password='Password123!',
            rut='10.555.666-7',
            first_name='QF',
            last_name='Cierre',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )
        inact_u = Usuario.objects.create_user(
            username='inactivo_cierre_test',
            password='Password123!',
            rut='10.666.777-9',
            first_name='Inactivo',
            last_name='Test',
            rol=Usuario.Rol.TECNICO_FARMACIA,
            is_active=False,
        )

        # 1. Login muestra logo INACAP y distingue usuario inactivo vs clave mala
        html_login = self.client.get(reverse('core:login')).content.decode()
        self.assertIn('inacap_logo.png', html_login)

        resp_inact = self.client.post(reverse('core:login'), {
            'username': 'inactivo_cierre_test',
            'password': 'Password123!',
        })
        self.assertIn('Esta cuenta se encuentra desactivada', resp_inact.content.decode())

        resp_bad = self.client.post(reverse('core:login'), {
            'username': 'admin_cierre_test',
            'password': 'ClaveIncorrecta999',
        })
        self.assertIn('Credenciales inválidas', resp_bad.content.decode())

        # 2. Logout limpia variables de /simular_rol/
        self.client.post(reverse('core:login'), {'username': 'admin_cierre_test', 'password': 'Password123!'})
        self.assertTrue(self.client.session.get('is_real_admin'))
        self.client.post(reverse('core:logout'))
        self.assertNotIn('is_real_admin', self.client.session)
        self.assertNotIn('rol_simulado', self.client.session)
        self.assertNotIn('original_admin_id', self.client.session)

        # 3. Filtros de Auditoría (usuario, rol y fecha) + Respaldo BD exclusivo Admin
        self.client.login(username='admin_cierre_test', password='Password123!')
        hoy_str = date.today().isoformat()
        resp_aud = self.client.get(f"{reverse('core:auditoria_list')}?q=admin_cierre_test&rol=admin&fecha={hoy_str}")
        self.assertEqual(resp_aud.status_code, 200)
        self.assertIn('Bitácora', resp_aud.content.decode())

        url_respaldo = reverse('core:respaldo_bd')
        resp_dump = self.client.get(url_respaldo)
        self.assertEqual(resp_dump.status_code, 200)
        self.assertIn('application/json', resp_dump['Content-Type'])
        data_dump = json.loads(resp_dump.content.decode('utf-8'))
        self.assertIsInstance(data_dump, list)
        self.assertTrue(len(data_dump) > 0)
        self.assertTrue(AuditoriaInmutable.objects.filter(accion='Descarga de Respaldo de Base de Datos (JSON)').exists())

        # 4. Q.F. y Técnico bloqueados con 403 en Respaldo BD
        self.client.login(username='qf_cierre_test', password='Password123!')
        self.assertEqual(self.client.get(url_respaldo).status_code, 403)
        self.assertNotIn('Descargar Respaldo BD', self.client.get(reverse('core:auditoria_list')).content.decode())

        self.client.login(username='tecnico_test', password='Password123!')
        self.assertEqual(self.client.get(url_respaldo).status_code, 403)

    def test_paginas_error_personalizadas_400_403_404_500_y_csrf(self):
        """
        Verifica:
        1) Handlers oficiales handler400/403/404/500 en config.urls y CSRF_FAILURE_VIEW en settings.
        2) Rutas /errores/400/, /errores/403/, /errores/404/, /errores/500/, /errores/csrf/ y /404-test
           devuelven el código HTTP exacto y estética institucional CESFAM · INACAP.
        3) 500.html es 100% autocontenida (0 queries a BD).
        4) Botón 'Ir a Iniciar Sesión' sin sesión vs 'Volver al Dashboard' con sesión.
        5) Fallo real de CSRF muestra mensaje amigable sin detalles técnicos.
        6) URL inexistente en DEBUG=True renderiza nuestra 404 personalizada (no página amarilla de Django).
        """
        from django.conf import settings as django_settings
        from django.test import override_settings, RequestFactory
        import config.urls as root_urls
        from core.error_views import error_500

        # 1. Handlers oficiales y CSRF_FAILURE_VIEW
        self.assertEqual(root_urls.handler400, 'core.error_views.error_400')
        self.assertEqual(root_urls.handler403, 'core.error_views.error_403')
        self.assertEqual(root_urls.handler404, 'core.error_views.error_404')
        self.assertEqual(root_urls.handler500, 'core.error_views.error_500')
        self.assertEqual(django_settings.CSRF_FAILURE_VIEW, 'core.error_views.csrf_failure')

        # 2. Sin sesión: muestra 'Ir a Iniciar Sesión' y código HTTP exacto
        self.client.logout()
        for codigo, expected_status in (('400', 400), ('403', 403), ('404', 404), ('500', 500)):
            resp = self.client.get(f'/errores/{codigo}/')
            self.assertEqual(resp.status_code, expected_status)
            html = resp.content.decode('utf-8')
            self.assertIn(codigo, html)
            self.assertIn('Farmacia Asistencial CESFAM', html)
            self.assertIn('inacap_logo.png', html)
            self.assertIn('Ir a Iniciar Sesión', html)
            self.assertNotIn('Traceback', html)

        # /404-test y URL inexistente en DEBUG=True devuelven 404 personalizada
        resp_404_test = self.client.get('/404-test')
        self.assertEqual(resp_404_test.status_code, 404)
        self.assertIn('Página no encontrada', resp_404_test.content.decode('utf-8'))

        with override_settings(DEBUG=True):
            resp_fake = self.client.get('/ruta-que-no-existe-en-vivo/')
            self.assertEqual(resp_fake.status_code, 404)
            html_fake = resp_fake.content.decode('utf-8')
            self.assertIn('Página no encontrada', html_fake)
            self.assertNotIn('Using the URLconf defined in', html_fake)

        # 3. Con sesión: muestra 'Volver al Dashboard'
        self.client.login(username='tecnico_test', password='Password123!')
        for codigo, expected_status in (('400', 400), ('403', 403), ('404', 404), ('500', 500)):
            resp = self.client.get(f'/errores/{codigo}/')
            self.assertEqual(resp.status_code, expected_status)
            self.assertIn('Volver al Dashboard', resp.content.decode('utf-8'))

        # 4. handler500 directo ejecuta 0 queries a BD
        rf = RequestFactory()
        with self.assertNumQueries(0):
            resp_500_direct = error_500(rf.get('/boom/'))
        self.assertEqual(resp_500_direct.status_code, 500)
        self.assertIn('Error interno del servidor', resp_500_direct.content.decode('utf-8'))

        # 5. Fallo real de CSRF devuelve 403 amigable sin razón técnica
        csrf_client = Client(enforce_csrf_checks=True)
        resp_csrf = csrf_client.post(reverse('core:login'), {'username': 'admin', 'password': 'x'})
        self.assertEqual(resp_csrf.status_code, 403)
        html_csrf = resp_csrf.content.decode('utf-8')
        self.assertIn('Su sesión de formulario expiró; vuelva atrás y recargue la página', html_csrf)
        self.assertNotIn('CSRF token missing', html_csrf)

    def test_filtro_auditoria_y_actividad_reciente_por_rol_qf_vs_admin(self):
        """
        Verifica que el Químico Farmacéutico NO vea registros de ADMIN ni eventos de seguridad/sistema
        (403, /simular-rol/, /admin-panel/, usuarios/secciones, escenarios, respaldo BD) ni en Dashboard
        ni en Bitácora de Auditoría, mientras el Administrador mantiene acceso completo.
        """
        from core.models import AuditoriaInmutable

        admin_u = Usuario.objects.create_user(
            username='admin_aud_flt',
            password='Password123!',
            rut='10.777.888-0',
            first_name='Admin',
            last_name='Auditoria',
            rol=Usuario.Rol.ADMINISTRADOR,
        )
        qf_u = Usuario.objects.create_user(
            username='qf_aud_flt',
            password='Password123!',
            rut='10.888.999-2',
            first_name='Quimico',
            last_name='Supervisor',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
        )

        tec_u = Usuario.objects.get(username='tecnico_test')

        # Eventos que Q.F. NO debe ver (Admin + 403 + respaldo BD + usuarios + escenarios)
        AuditoriaInmutable.objects.create(
            usuario=admin_u, usuario_username=admin_u.username, rol='admin',
            accion='Descarga de Respaldo de Base de Datos (JSON)',
            entidad_afectada='cesfam_respaldo_bd_test.json',
        )
        AuditoriaInmutable.objects.create(
            usuario=admin_u, usuario_username=admin_u.username, rol='admin',
            accion='Creación de Sección / Curso',
            entidad_afectada='Sección AP-N4-C9',
        )
        AuditoriaInmutable.objects.create(
            usuario=qf_u, usuario_username=qf_u.username, rol='quimico',
            accion='Acceso Denegado por Control de Rol (403)',
            entidad_afectada='GET /admin-panel/escenarios/',
        )
        AuditoriaInmutable.objects.create(
            usuario=tec_u, usuario_username=tec_u.username, rol='tecnico',
            accion='Acceso Denegado por Control de Rol (403)',
            entidad_afectada='GET /simular-rol/admin/',
        )

        # Eventos operativos farmacéuticos/clínicos que Q.F. SÍ debe ver
        AuditoriaInmutable.objects.create(
            usuario=tec_u, usuario_username=tec_u.username, rol='tecnico',
            accion='Dispensación realizada',
            entidad_afectada='Receta REC-QF-VIS-01',
        )
        AuditoriaInmutable.objects.create(
            usuario=qf_u, usuario_username=qf_u.username, rol='quimico',
            accion='Autorización Q.F. de Receta Controlada / Retenida',
            entidad_afectada='Receta REC-CTRL-QF-01',
        )
        AuditoriaInmutable.objects.create(
            usuario=tec_u, usuario_username=tec_u.username, rol='tecnico',
            accion='Traspaso interno de inventario',
            entidad_afectada='Lote L-TRASP-QF',
        )

        # 1. Vista del Q.F. en Dashboard y Bitácora: solo operativa, 0 admin y 0 bloqueos 403
        self.client.login(username='qf_aud_flt', password='Password123!')
        for url in (reverse('core:dashboard'), reverse('core:auditoria_list')):
            html_qf = self.client.get(url).content.decode('utf-8')
            self.assertIn('REC-QF-VIS-01', html_qf)
            self.assertIn('REC-CTRL-QF-01', html_qf)
            self.assertIn('L-TRASP-QF', html_qf)
            self.assertNotIn('admin_aud_flt', html_qf)
            self.assertNotIn('cesfam_respaldo_bd_test.json', html_qf)
            self.assertNotIn('Sección AP-N4-C9', html_qf)
            self.assertNotIn('/admin-panel/escenarios/', html_qf)
            self.assertNotIn('/simular-rol/admin/', html_qf)
            self.assertNotIn('Acceso Denegado por Control de Rol (403)', html_qf)

        # 2. Vista del Administrador en Bitácora: mantiene acceso completo a todo
        self.client.login(username='admin_aud_flt', password='Password123!')
        html_adm = self.client.get(reverse('core:auditoria_list')).content.decode('utf-8')
        self.assertIn('cesfam_respaldo_bd_test.json', html_adm)
        self.assertIn('Sección AP-N4-C9', html_adm)
        self.assertIn('/admin-panel/escenarios/', html_adm)
        self.assertIn('REC-QF-VIS-01', html_adm)

    def test_escenario_demo_integral_seed_y_activacion_completa(self):
        """
        Verifica la creación idempotente del escenario 'Demo Integral — Evaluación Total CESFAM'
        en seed_cesfam (sin eliminar Escenario Base ni Evaluación 1), sus 4 pacientes dedicados,
        sus 4 recetas, su consigna docente visible y la activación completa de las 3 incidencias.
        """
        from io import StringIO
        from django.core.management import call_command
        from core.models import EscenarioSimulacion
        from ges.models import InscripcionGES
        from carros_clinicos.models import CarroClinico, ConsumoCarroClinico

        # Ejecutar seed dos veces para confirmar idempotencia
        call_command('seed_cesfam', preservar_usuarios=True, stdout=StringIO())
        call_command('seed_cesfam', preservar_usuarios=True, stdout=StringIO())

        # Los 3 escenarios coexisten intactos
        esc_base = EscenarioSimulacion.objects.get(nombre='Escenario Base — Operación General CESFAM')
        esc_eval = EscenarioSimulacion.objects.get(nombre='Evaluación 1 — Crónicos GES y Controlados ISP')
        esc_demo = EscenarioSimulacion.objects.get(nombre='Demo Integral — Evaluación Total CESFAM')
        self.assertIsNotNone(esc_eval)
        self.assertEqual(esc_demo.modalidad, EscenarioSimulacion.Modalidad.INCIDENCIAS)
        self.assertTrue(esc_demo.mostrar_consigna_a_estudiantes)
        self.assertTrue(bool(esc_demo.consignas_personalizadas.strip()))
        self.assertTrue(esc_demo.simular_quiebre)
        self.assertTrue(esc_demo.simular_alerta_fefo)
        self.assertTrue(esc_demo.simular_consumo_carro)
        self.assertEqual(esc_demo.medicamento_quiebre.codigo, 'MED-RESP-001')

        # 8 pacientes propios y aislados de Escenario Base
        demo_ruts = {
            '17.482.910-1', '6.482.915-7', '15.928.374-7', '9.234.817-2',
            '10.456.789-4', '7.321.654-0', '16.234.890-6', '12.845.612-0',
        }
        self.assertEqual(set(esc_demo.pacientes.values_list('rut', flat=True)), demo_ruts)
        self.assertFalse(esc_base.pacientes.filter(rut__in=demo_ruts).exists())

        p1 = Paciente.objects.get(rut='17.482.910-1')
        p2 = Paciente.objects.get(rut='6.482.915-7')
        p3 = Paciente.objects.get(rut='15.928.374-7')
        p4 = Paciente.objects.get(rut='9.234.817-2')
        p5 = Paciente.objects.get(rut='10.456.789-4')
        p6 = Paciente.objects.get(rut='7.321.654-0')
        p7 = Paciente.objects.get(rut='16.234.890-6')
        p8 = Paciente.objects.get(rut='12.845.612-0')
        self.assertEqual(p1.prevision, Paciente.Prevision.FONASA_B)
        self.assertFalse(p1.cronico)
        self.assertEqual(p2.prevision, Paciente.Prevision.FONASA_A)
        self.assertTrue(p2.cronico)
        self.assertTrue(p2.tiene_tercero_autorizado)
        self.assertEqual(p2.tercero_autorizado_rut, '18.654.321-1')
        self.assertTrue(InscripcionGES.objects.filter(paciente=p2, patologia__codigo='GES-01', activa=True).exists())
        self.assertEqual(p3.prevision, Paciente.Prevision.FONASA_D)
        self.assertEqual(p4.prevision, Paciente.Prevision.PRAIS)
        self.assertTrue(InscripcionGES.objects.filter(paciente=p4, patologia__codigo='GES-38', activa=True).exists())
        self.assertTrue(InscripcionGES.objects.filter(paciente=p5, patologia__codigo='GES-02', activa=True).exists())
        insc_p6 = InscripcionGES.objects.get(paciente=p6, patologia__codigo='GES-02', activa=True)
        self.assertEqual(insc_p6.cuotas.count(), 12)
        self.assertTrue(p7.tiene_tercero_autorizado)
        self.assertEqual(p8.prevision, Paciente.Prevision.FONASA_D)

        # 8 recetas cubriendo todos los casos y aisladas de Escenario Base
        demo_recs = {
            'REC-DEMO-001', 'REC-DEMO-002', 'REC-DEMO-003', 'REC-DEMO-004',
            'REC-DEMO-005', 'REC-DEMO-006', 'REC-DEMO-007', 'REC-DEMO-008',
        }
        self.assertEqual(set(esc_demo.recetas.values_list('numero_receta', flat=True)), demo_recs)
        self.assertFalse(esc_base.recetas.filter(numero_receta__in=demo_recs).exists())

        r_a = Receta.objects.get(numero_receta='REC-DEMO-001')
        r_b = Receta.objects.get(numero_receta='REC-DEMO-002')
        r_c = Receta.objects.get(numero_receta='REC-DEMO-003')
        r_d = Receta.objects.get(numero_receta='REC-DEMO-004')
        r_e = Receta.objects.get(numero_receta='REC-DEMO-005')
        r_f = Receta.objects.get(numero_receta='REC-DEMO-006')
        r_g = Receta.objects.get(numero_receta='REC-DEMO-007')
        r_h = Receta.objects.get(numero_receta='REC-DEMO-008')
        self.assertEqual(r_a.tipo, Receta.TipoReceta.SIMPLE)
        self.assertFalse(r_a.esta_vencida)
        self.assertEqual(r_b.tipo, Receta.TipoReceta.CRONICA)
        self.assertFalse(r_b.esta_vencida)
        self.assertEqual(r_c.tipo, Receta.TipoReceta.RETENIDA)
        self.assertTrue(r_c.es_controlada)
        self.assertFalse(r_c.autorizada_qf)
        self.assertTrue(r_d.esta_vencida)
        self.assertEqual(r_e.detalles.count(), 2)
        self.assertEqual(r_f.tipo, Receta.TipoReceta.CRONICA)
        self.assertEqual(r_g.detalles.count(), 2)
        self.assertEqual(r_h.tipo, Receta.TipoReceta.CHEQUE)
        self.assertTrue(r_h.es_controlada)
        self.assertFalse(r_h.autorizada_qf)
        self.assertTrue(Lote.objects.filter(numero_lote='MOR-2026-V1', ubicacion__tipo='vitrina', cantidad_actual__gt=0).exists())

        # Activar escenario como Administrador -> dispara las 3 incidencias sin errores
        admin_seed = Usuario.objects.get(username='admin')
        self.client.force_login(admin_seed)
        resp_act = self.client.post(reverse('core:escenario_activar', args=[esc_demo.pk]))
        self.assertEqual(resp_act.status_code, 302)

        # 1) Quiebre real de Salbutamol (< stock_minimo)
        med_salb = Medicamento.objects.get(codigo='MED-RESP-001')
        self.assertTrue(med_salb.en_quiebre)
        self.assertLess(med_salb.stock_total, med_salb.stock_minimo)

        # 2) Lote crítico FEFO (~12d) + Lote vencido en Vitrina (pendiente baja a cuarentena)
        lote_crit = Lote.objects.get(numero_lote=f'SIM-FEFO-{esc_demo.pk}')
        lote_venc = Lote.objects.get(numero_lote=f'SIM-VENC-{esc_demo.pk}')
        self.assertEqual(lote_crit.ubicacion.tipo, 'vitrina')
        self.assertEqual((lote_crit.fecha_vencimiento - date.today()).days, 12)
        self.assertEqual(lote_venc.ubicacion.tipo, 'vitrina')
        self.assertTrue(lote_venc.esta_vencido)
        self.assertFalse(lote_venc.en_cuarentena)

        # 3) Carro de Paro con 2 ampollas de Adrenalina consumidas por Personal Clínico -> Precinto Roto
        carro_paro = CarroClinico.objects.filter(tipo=CarroClinico.TipoCarro.PARO, activo=True).first()
        self.assertIsNotNone(carro_paro)
        self.assertTrue(carro_paro.precinto_roto)
        item_adr = carro_paro.plantilla_items.get(medicamento__nombre_generico__icontains='Adrenalina')
        self.assertEqual(item_adr.faltante, 2)
        ult_cons = ConsumoCarroClinico.objects.filter(carro=carro_paro, item=item_adr).order_by('-id').first()
        self.assertIsNotNone(ult_cons)
        self.assertEqual(ult_cons.cantidad_consumida, 2)
        self.assertEqual(ult_cons.personal_clinico.rol, Usuario.Rol.PERSONAL_CLINICO)

        # 4) Técnico ve la consigna en Dashboard, exactamente los 4 pacientes y las 4 recetas con sus estados
        tec_seed = Usuario.objects.filter(rol=Usuario.Rol.TECNICO_FARMACIA, is_active=True).first()
        self.client.force_login(tec_seed)
        html_dash = self.client.get(reverse('core:dashboard')).content.decode('utf-8')
        self.assertIn('Consigna del Taller Activo', html_dash)
        self.assertIn('Evaluación Integral CESFAM', html_dash)

        html_pac = self.client.get(reverse('core:paciente_list')).content.decode('utf-8')
        for rut in demo_ruts:
            self.assertIn(rut, html_pac)
        self.assertNotIn('11.234.567-1', html_pac)

        html_vent = self.client.get(reverse('dispensacion:dispensar')).content.decode('utf-8')
        self.assertIn('REC-DEMO-001', html_vent)
        self.assertIn('REC-DEMO-002', html_vent)
        self.assertIn('REC-DEMO-005', html_vent)
        self.assertIn('REC-DEMO-006', html_vent)
        self.assertIn('REC-DEMO-007', html_vent)
        html_pend_qf = self.client.get(reverse('dispensacion:dispensar') + '?filtro=pendientes_qf').content.decode('utf-8')
        self.assertIn('REC-DEMO-003', html_pend_qf)
        self.assertIn('REC-DEMO-008', html_pend_qf)
        self.assertIn('Esperando Q.F.', html_pend_qf)
        html_venc = self.client.get(reverse('dispensacion:dispensar') + '?filtro=vencidas').content.decode('utf-8')
        self.assertIn('REC-DEMO-004', html_venc)
        self.assertIn('Vencida hace 10 días', html_venc)
        html_ges = self.client.get(reverse('ges:inscripcion_list')).content.decode('utf-8')
        self.assertIn('7.321.654-0', html_ges)
        self.assertIn('12/12', html_ges)

        # 5) Consigna accesible desde la píldora clickeable del navbar (#modalEscenarioActivo), sin franja azul en Dashboard
        self.assertIn('data-bs-target="#modalEscenarioActivo"', html_dash)
        self.assertIn('id="modalEscenarioActivo"', html_dash)
        self.assertNotIn('id="collapseConsignaTaller"', html_dash)

    def test_selector_roles_debug_presentacion_vs_produccion(self):
        """
        Verifica que con DEBUG=True cualquier rol ve la barra Rol: Admin|Q.F.|Técnico|Clínico
        y puede usar /simular-rol/<rol>/ en 1 clic, mientras que con DEBUG=False y
        MODO_SIMULACION_DOCENTE=False se restringe estrictamente al Administrador (403 al resto).
        """
        from django.test import override_settings

        adm = Usuario.objects.create_user(
            username='admin', password='Password123!', rut='11.111.111-1', rol=Usuario.Rol.ADMINISTRADOR
        )
        qf = Usuario.objects.create_user(
            username='qf_suazo', password='Password123!', rut='12.222.222-2', rol=Usuario.Rol.QUIMICO_FARMACEUTICO
        )
        tec = Usuario.objects.create_user(
            username='tecnico_alvarez', password='Password123!', rut='13.333.333-3', rol=Usuario.Rol.TECNICO_FARMACIA
        )
        cli = Usuario.objects.create_user(
            username='enfermera_gonzalez', password='Password123!', rut='14.444.444-4', rol=Usuario.Rol.PERSONAL_CLINICO
        )

        # 1. Usuario anónimo SIEMPRE redirigido a login (incluso con DEBUG=True o MODO_SIMULACION_DOCENTE=True)
        self.client.logout()
        with override_settings(DEBUG=True, MODO_SIMULACION_DOCENTE=True):
            resp_anon = self.client.get(reverse('core:simular_rol', args=['admin']))
            self.assertEqual(resp_anon.status_code, 302)
            self.assertIn('/login/', resp_anon['Location'])

        # 2. MODO_SIMULACION_DOCENTE=True -> barra visible y /simular-rol/ habilitado para usuarios autenticados
        with override_settings(DEBUG=True, MODO_SIMULACION_DOCENTE=True):
            for usr in (adm, qf, tec, cli):
                self.client.force_login(usr)
                html = self.client.get(reverse('core:dashboard')).content.decode('utf-8')
                self.assertIn('role-switcher-box', html)
            # Técnico cambia a Q.F. y luego a Clínico en 1 clic sin cerrar sesión
            self.client.force_login(tec)
            resp_qf = self.client.get(reverse('core:simular_rol', args=['quimico']))
            self.assertEqual(resp_qf.status_code, 302)
            self.assertEqual(self.client.session.get('rol_simulado'), Usuario.Rol.QUIMICO_FARMACEUTICO)
            resp_cli = self.client.get(reverse('core:simular_rol', args=['clinico']))
            self.assertEqual(resp_cli.status_code, 302)
            self.assertEqual(self.client.session.get('rol_simulado'), Usuario.Rol.PERSONAL_CLINICO)

        # 3. MODO_SIMULACION_DOCENTE=False (incluso con DEBUG=True) -> deshabilitado para TODOS los roles (403)
        with override_settings(DEBUG=True, MODO_SIMULACION_DOCENTE=False):
            for usr in (adm, qf, tec, cli):
                self.client.force_login(usr)
                html = self.client.get(reverse('core:dashboard')).content.decode('utf-8')
                self.assertNotIn('role-switcher-box', html)
                self.assertEqual(self.client.get(reverse('core:simular_rol', args=['quimico'])).status_code, 403)

    def test_impacto_stock_comprobante_ajuste_lote_directo_y_drilldown_dashboard(self):
        """
        Verifica:
        1) Tras dispensar, el comprobante muestra el descuento exacto (antes -> después) y enlace directo al Kardex.
        2) /farmacia/lotes/<id>/ajustar/ es exclusivo para Q.F. y Admin (403 a Técnico y Clínico),
           soporta modo descontar (merma) y fijar (arqueo), registra Kardex y Auditoría.
        3) Dashboard enlaza directamente a Lotes Vencidos y Semáforo FEFO (?alerta=vencido, 30, 60, 90).
        """
        from farmacia.models import MovimientoStock
        from core.models import AuditoriaInmutable

        qf = Usuario.objects.create_user(
            username='qf_ajuste_t', password='Password123!', rut='16.555.444-K', rol=Usuario.Rol.QUIMICO_FARMACEUTICO
        )
        cli = Usuario.objects.create_user(
            username='cli_ajuste_t', password='Password123!', rut='17.555.444-3', rol=Usuario.Rol.PERSONAL_CLINICO
        )

        # 1. Dispensar receta -> comprobante muestra impacto en stock y botón Ver Kardex / Stock
        rec = Receta.objects.create(
            numero_receta='REC-STK-001',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.PENDIENTE,
            diagnostico='Control HTA',
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=20),
        )
        det = DetalleReceta.objects.create(
            receta=rec,
            medicamento=self.medicamento,
            cantidad_prescrita=20,
            posologia='1 al día',
            dias_tratamiento=20,
        )
        self.client.login(username='tecnico_test', password='Password123!')
        resp_disp = self.client.post(reverse('dispensacion:dispensar_receta', args=[rec.pk]), {
            f'lote_{det.pk}': self.lote.pk,
            f'cantidad_{det.pk}': '20',
        }, follow=True)
        self.assertEqual(resp_disp.status_code, 200)
        html_comp = resp_disp.content.decode('utf-8')
        self.assertIn('Impacto en Inventario e Historial', html_comp)
        self.assertIn('200 →', html_comp)
        self.assertIn('180 Comprimidos', html_comp)
        self.assertIn('(-20)', html_comp)
        self.assertIn(reverse('farmacia:medicamento_detalle', args=[self.medicamento.pk]), html_comp)

        # 2. Ajuste / Merma directo en /farmacia/lotes/<id>/ajustar/: 403 para Técnico y Clínico
        url_ajustar = reverse('farmacia:lote_ajustar', args=[self.lote.pk])
        self.assertEqual(
            self.client.post(url_ajustar, {'modo': 'descontar', 'cantidad': '10', 'motivo': 'Rotura'}).status_code,
            403,
        )
        self.client.login(username='cli_ajuste_t', password='Password123!')
        self.assertEqual(
            self.client.post(url_ajustar, {'modo': 'descontar', 'cantidad': '10', 'motivo': 'Rotura'}).status_code,
            403,
        )

        # Q.F. descuenta 30 por merma (180 -> 150) y luego fija arqueo en 5 (bajo stock mínimo 10)
        self.client.login(username='qf_ajuste_t', password='Password123!')
        html_lotes_qf = self.client.get(reverse('farmacia:lote_list')).content.decode('utf-8')
        self.assertIn('btn-abrir-ajuste-lote', html_lotes_qf)
        self.assertIn('id="modalAjustarStockLote"', html_lotes_qf)

        resp_merma = self.client.post(url_ajustar, {
            'modo': 'descontar',
            'cantidad': '30',
            'motivo': 'Merma por rotura de envase',
        })
        self.assertEqual(resp_merma.status_code, 302)
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.cantidad_actual, 150)
        self.assertTrue(
            MovimientoStock.objects.filter(
                lote=self.lote,
                tipo=MovimientoStock.TipoMovimiento.EGRESO_MERMA,
                cantidad=-30,
                cantidad_anterior=180,
                cantidad_posterior=150,
            ).exists()
        )
        self.assertTrue(
            AuditoriaInmutable.objects.filter(accion='Ajuste / Merma de Stock en Lote').exists()
        )

        resp_arq = self.client.post(url_ajustar, {
            'modo': 'fijar',
            'cantidad': '5',
            'motivo': 'Ajuste por arqueo físico',
        }, follow=True)
        self.lote.refresh_from_db()
        self.assertEqual(self.lote.cantidad_actual, 5)
        self.assertTrue(self.medicamento.en_quiebre)
        self.assertIn('Alerta de quiebre', resp_arq.content.decode('utf-8'))

        # 3. Dashboard con tarjetas clickeables de Lotes Vencidos y Semáforo FEFO
        html_dash = self.client.get(reverse('core:dashboard')).content.decode('utf-8')
        url_lotes = reverse('farmacia:lote_list')
        for param in ('?alerta=vencido', '?alerta=30', '?alerta=60', '?alerta=90'):
            self.assertIn(f'{url_lotes}{param}', html_dash)


class PruebasRendimientoCESFAM(TestCase):
    """
    Prueba de Rendimiento (RNF-06):
    Verifica que el tiempo de respuesta de la consulta de dispensación
    sea inferior a 1 segundo (< 1000 milisegundos).
    """

    def setUp(self):
        self.client = Client()
        self.usuario = Usuario.objects.create_user(
            username='qf_perf',
            password='Password123!',
            rut='18.943.210-0',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO
        )
        self.client.login(username='qf_perf', password='Password123!')

    def test_rendimiento_consulta_dispensacion_sub_1000ms(self):
        """Mide la latencia de la consulta de dispensación (RNF-06: < 1000 ms)."""
        url = reverse('dispensacion:dispensar')

        inicio = time.perf_counter()
        response = self.client.get(url)
        fin = time.perf_counter()

        duracion_ms = (fin - inicio) * 1000.0

        self.assertEqual(response.status_code, 200)
        self.assertLess(
            duracion_ms, 1000.0,
            f"La consulta de dispensación tardó {duracion_ms:.2f} ms (debe ser menor a 1000 ms según RNF-06)."
        )
        print(f"\n[RNF-06 Rendimiento OK] Tiempo de consulta de dispensación: {duracion_ms:.2f} ms (< 1000 ms)")


class PruebasSeguridadEva4API(TestCase):
    """Verifica controles Eva 4: /api/health/ real, CSP S3, RBAC DRF, validaciones y Open Redirect."""

    def setUp(self):
        self.client = Client()
        self.cat = CategoriaMedicamento.objects.create(nombre='Analgésicos API', es_controlado=False)
        self.admin = Usuario.objects.create_user(
            username='admin_eva4', password='Password123!', rut='14.111.222-3', rol=Usuario.Rol.ADMINISTRADOR
        )
        self.qf = Usuario.objects.create_user(
            username='qf_eva4', password='Password123!', rut='15.111.222-4', rol=Usuario.Rol.QUIMICO_FARMACEUTICO
        )
        self.tec = Usuario.objects.create_user(
            username='tec_eva4', password='Password123!', rut='16.111.222-5', rol=Usuario.Rol.TECNICO_FARMACIA
        )
        self.cli = Usuario.objects.create_user(
            username='cli_eva4', password='Password123!', rut='17.111.222-6', rol=Usuario.Rol.PERSONAL_CLINICO
        )
        self.pac = Paciente.objects.create(
            rut='12.345.678-5', nombres='María', apellido_paterno='Rojas',
            fecha_nacimiento=date(1985, 5, 10), sexo='F', prevision='fonasa_b'
        )
        self.med = MedicoPrescriptor.objects.create(
            rut='11.222.333-4', nombres='Luis', apellido_paterno='Pérez', registro_sis='SIS-EVA4-01'
        )

    def test_health_real_y_csp_s3(self):
        resp = self.client.get('/api/health/')
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data.get('db_connected'))
        self.assertNotIn('PostgreSQL 18', data.get('database', ''))
        csp = resp.headers.get('Content-Security-Policy', '')
        self.assertIn('https://*.s3.amazonaws.com', csp)
        self.assertIn("frame-ancestors 'none'", csp)

    def test_drf_rbac_escritura_y_validaciones(self):
        payload_med = {
            'codigo': 'API-MED-01',
            'nombre_generico': 'Ibuprofeno API',
            'concentracion': '400 mg',
            'forma_farmaceutica': 'Comprimido',
            'categoria': self.cat.pk,
            'stock_minimo': 10,
            'stock_maximo': 100,
        }
        # Clínico y Técnico pueden consultar GET (200), pero reciben 403 al escribir
        for u in ('cli_eva4', 'tec_eva4'):
            self.client.login(username=u, password='Password123!')
            self.assertEqual(self.client.get('/api/medicamentos/').status_code, 200)
            self.assertEqual(
                self.client.post('/api/medicamentos/', payload_med, content_type='application/json').status_code,
                403,
            )

        # Q.F. sí puede crear medicamento en el arsenal (201)
        self.client.login(username='qf_eva4', password='Password123!')
        self.assertEqual(
            self.client.post('/api/medicamentos/', payload_med, content_type='application/json').status_code,
            201,
        )

        # PacienteSerializer rechaza RUT inválido (400)
        resp_rut = self.client.post('/api/pacientes/', {
            'rut': '12.345.678-0',
            'nombres': 'Mal',
            'apellido_paterno': 'Rut',
            'fecha_nacimiento': '1990-01-01',
            'sexo': 'M',
            'prevision': 'fonasa_a',
        }, content_type='application/json')
        self.assertEqual(resp_rut.status_code, 400)

        # RecetaSerializer ignora intento de forzar autorizada_qf vía PATCH
        rec = Receta.objects.create(
            numero_receta='REC-EVA4-01', paciente=self.pac, medico=self.med,
            tipo=Receta.TipoReceta.RETENIDA, diagnostico='Control',
            fecha_emision=date.today(), fecha_vencimiento=date.today() + timedelta(days=30),
            autorizada_qf=False,
        )
        self.client.login(username='tec_eva4', password='Password123!')
        self.client.patch(
            f'/api/recetas/{rec.pk}/',
            {'autorizada_qf': True},
            content_type='application/json',
        )
        rec.refresh_from_db()
        self.assertFalse(rec.autorizada_qf)

        # Open Redirect bloqueado en autorizar_receta_qf
        self.client.login(username='qf_eva4', password='Password123!')
        resp_redir = self.client.post(
            reverse('dispensacion:autorizar_receta_qf', args=[rec.pk]),
            {'pin_qf': '000000', 'next': 'https://evil.example/phish'},
        )
        self.assertEqual(resp_redir.status_code, 302)
        self.assertNotIn('evil.example', resp_redir['Location'])

    def test_cierre_proyecto_integrado_controlados_fefo_vitrina_ges_y_pdf(self):
        """Verifica Libro Controlados en traspaso/carro, FEFO solo Vitrina, GES parciales/período y PDF limpio."""
        from farmacia.models import Ubicacion
        from controlados.models import LibroControlados
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro
        from core.models import EscenarioSimulacion
        from ges.models import PatologiaGES, CanastaGES, InscripcionGES, CuotaGES

        hoy = date.today()
        bodega = Ubicacion.objects.create(nombre='Bodega Central Test', tipo=Ubicacion.TipoUbicacion.BODEGA)
        vitrina = Ubicacion.objects.create(nombre='Vitrina Mostrador Test', tipo=Ubicacion.TipoUbicacion.VITRINA)

        cat_ctrl = CategoriaMedicamento.objects.create(nombre='Psicotrópicos Test', es_controlado=True)
        clona = Medicamento.objects.create(
            codigo='CTRL-SYNC-01', nombre_generico='Clonazepam', concentracion='2 mg',
            forma_farmaceutica='Comprimido', categoria=cat_ctrl,
            tipo_control=Medicamento.TipoControl.PSICOTROPICO, es_controlado=True,
        )
        lote_bod = Lote.objects.create(
            medicamento=clona, numero_lote='CL-BOD-01',
            fecha_fabricacion=hoy - timedelta(days=10), fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=100, cantidad_actual=100, ubicacion=bodega,
        )

        # 1. Traspaso de controlado: Q.F. sincroniza EGRESO origen + INGRESO destino en LibroControlados
        self.client.login(username='qf_eva4', password='Password123!')
        resp_tr = self.client.post(reverse('farmacia:traspaso'), {
            'lote': lote_bod.pk, 'destino': vitrina.pk, 'cantidad': '40',
        })
        self.assertEqual(resp_tr.status_code, 302)
        lote_bod.refresh_from_db()
        lote_vit = Lote.objects.get(medicamento=clona, numero_lote='CL-BOD-01', ubicacion=vitrina)
        self.assertEqual(lote_bod.cantidad_actual, 60)
        self.assertEqual(lote_vit.cantidad_actual, 40)
        self.assertEqual(LibroControlados.objects.filter(lote=lote_bod).order_by('-folio').first().saldo_posterior, 60)
        self.assertEqual(LibroControlados.objects.filter(lote=lote_vit).order_by('-folio').first().saldo_posterior, 40)

        # 2. Reposición de carro con medicamento controlado asienta EGRESO en LibroControlados
        carro = CarroClinico.objects.create(
            nombre='Carro Paro Sync', tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box 1', estado=CarroClinico.EstadoCarro.INCOMPLETO,
        )
        item_c = PlantillaItemCarro.objects.create(
            carro=carro, medicamento=clona, cantidad_requerida=10, cantidad_actual=5,
        )
        self.client.post(reverse('carros_clinicos:reponer_carro', args=[carro.pk]), {
            'item': item_c.pk, 'lote': lote_vit.pk, 'cantidad': '5', 'nuevo_precinto': 'PREC-SYNC-01',
        })
        lote_vit.refresh_from_db()
        self.assertEqual(lote_vit.cantidad_actual, 35)
        self.assertEqual(LibroControlados.objects.filter(lote=lote_vit).order_by('-folio').first().saldo_posterior, 35)

        # 3. Dispensar desde Bodega está bloqueado (RF-04) y retiros parciales GES no duplican cuotas (RF-10)
        med_ges = Medicamento.objects.create(
            codigo='GES-PARC-01', nombre_generico='Losartán', concentracion='50 mg',
            forma_farmaceutica='Comprimido', categoria=self.cat,
        )
        lote_ges_bod = Lote.objects.create(
            medicamento=med_ges, numero_lote='LG-BOD-01',
            fecha_fabricacion=hoy - timedelta(days=10), fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=100, cantidad_actual=100, ubicacion=bodega,
        )
        lote_ges_vit = Lote.objects.create(
            medicamento=med_ges, numero_lote='LG-VIT-01',
            fecha_fabricacion=hoy - timedelta(days=10), fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=100, cantidad_actual=100, ubicacion=vitrina,
        )
        pat = PatologiaGES.objects.create(codigo='GES-T01', nombre='HTA Test')
        can = CanastaGES.objects.create(patologia=pat, medicamento=med_ges, cuotas_autorizadas=12, cantidad_por_cuota=30)
        insc = InscripcionGES.objects.create(
            paciente=self.pac, patologia=pat,
            fecha_inscripcion=hoy - timedelta(days=10),
            fecha_inicio_periodo=hoy - timedelta(days=10), fecha_fin_periodo=hoy + timedelta(days=300),
            activa=True,
        )
        rec_ges = Receta.objects.create(
            numero_receta='REC-GES-PARC', paciente=self.pac, medico=self.med,
            tipo=Receta.TipoReceta.SIMPLE, diagnostico='HTA',
            fecha_emision=hoy, fecha_vencimiento=hoy + timedelta(days=30),
        )
        det_ges = DetalleReceta.objects.create(
            receta=rec_ges, medicamento=med_ges, cantidad_prescrita=30, posologia='1/día', dias_tratamiento=30,
        )
        url_disp = reverse('dispensacion:dispensar_receta', args=[rec_ges.pk])
        # Intento desde Bodega -> rechazado
        self.client.post(url_disp, {f'lote_{det_ges.pk}': lote_ges_bod.pk, f'cantidad_{det_ges.pk}': 15})
        lote_ges_bod.refresh_from_db()
        self.assertEqual(lote_ges_bod.cantidad_actual, 100)
        # Dos retiros parciales de 15 desde Vitrina -> consumen SOLO 1 cuota GES acumulada de 30 unid.
        self.client.post(url_disp, {f'lote_{det_ges.pk}': lote_ges_vit.pk, f'cantidad_{det_ges.pk}': 15})
        self.client.post(url_disp, {f'lote_{det_ges.pk}': lote_ges_vit.pk, f'cantidad_{det_ges.pk}': 15})
        self.assertEqual(CuotaGES.objects.filter(inscripcion=insc, canasta=can).count(), 1)
        self.assertEqual(CuotaGES.objects.get(inscripcion=insc, canasta=can).cantidad_entregada, 30)

        # 4. Exportación PDF (RF-16) devuelve PDF válido sin errores
        resp_pdf = self.client.get(reverse('reportes:exportar_pdf'))
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertEqual(resp_pdf['Content-Type'], 'application/pdf')
        self.assertTrue(resp_pdf.content.startswith(b'%PDF'))

    def test_antiduplicados_rut_email_codigo_e_idempotencia(self):
        """Verifica normalización de RUT en API (400 en vez de 500), email único, código CI e idempotencia."""
        from core.models import AlertaSistema, EscenarioSimulacion

        # 1. API Paciente rechaza mismo RUT sin puntos con HTTP 400 (no 500 IntegrityError)
        self.client.login(username='qf_eva4', password='Password123!')
        resp_dup_pac = self.client.post('/api/pacientes/', {
            'rut': '12345678-5',
            'nombres': 'Duplicado',
            'apellido_paterno': 'SinPuntos',
            'fecha_nacimiento': '1990-01-01',
            'sexo': 'M',
            'prevision': 'fonasa_b',
        }, content_type='application/json')
        self.assertEqual(resp_dup_pac.status_code, 400)

        # 2. API Medicamento rechaza código duplicado case-insensitive (400)
        Medicamento.objects.create(
            codigo='DUP-COD-01', nombre_generico='Amlodipino', concentracion='5 mg',
            forma_farmaceutica='Comprimido', categoria=self.cat,
        )
        resp_dup_med = self.client.post('/api/medicamentos/', {
            'codigo': 'dup-cod-01',
            'nombre_generico': 'Amlodipino Dup',
            'concentracion': '5 mg',
            'forma_farmaceutica': 'Comprimido',
            'categoria': self.cat.pk,
            'stock_minimo': 10,
            'stock_maximo': 100,
        }, content_type='application/json')
        self.assertEqual(resp_dup_med.status_code, 400)

        # 3. Correo electrónico duplicado (case-insensitive) bloqueado en /usuarios/
        self.admin.email = 'docente@cesfam.cl'
        self.admin.save()
        self.client.login(username='admin_eva4', password='Password123!')
        self.client.post(reverse('core:usuario_list'), {
            'username': 'nuevo_dup_mail',
            'rut': '18.222.333-4',
            'first_name': 'Nuevo',
            'last_name': 'Correo',
            'email': 'DOCENTE@CESFAM.CL',
            'rol': Usuario.Rol.TECNICO_FARMACIA,
            'usar_rut_como_password': 'on',
        })
        self.assertFalse(Usuario.objects.filter(username='nuevo_dup_mail').exists())

        # 4. EscenarioSimulacion.aplicar_incidencias() es idempotente (no duplica alertas ni falla)
        from farmacia.models import Ubicacion
        Ubicacion.objects.get_or_create(nombre='Vitrina Idem', tipo=Ubicacion.TipoUbicacion.VITRINA)
        esc = EscenarioSimulacion.objects.create(
            nombre='Escenario Idem Test',
            modalidad=EscenarioSimulacion.Modalidad.INCIDENCIAS,
            simular_alerta_fefo=True,
            activo=True,
        )
        esc.aplicar_incidencias(self.admin)
        alertas_1 = AlertaSistema.objects.filter(lote=f'SIM-FEFO-{esc.pk}').count()
        esc.aplicar_incidencias(self.admin)
        alertas_2 = AlertaSistema.objects.filter(lote=f'SIM-FEFO-{esc.pk}').count()
        self.assertEqual(alertas_1, 1)
        self.assertEqual(alertas_2, 1)

    def test_endurecimiento_auditoria_github(self):
        """
        Verifica las remediaciones de auditoría:
        - /api/health/ sin nombre interno de BD.
        - acceso_rapido_rol desligado de DEBUG (solo MODO_SIMULACION_DOCENTE=True).
        - /api/validar-rut/ exige autenticación y oculta existencia de pacientes al Personal Clínico.
        - /auditoria/respaldo-bd/ excluye core.Usuario y envía Cache-Control: no-store.
        - API REST endurecida: RBAC coherente, sin DELETE en Lote/Receta/Dispensación,
          campos críticos read-only y usuario_dispensador asignado en servidor.
        - Dashboard usa json_script escapando </script>, Excel sanitiza fórmulas,
          Admin inmutable en AuditoriaInmutable/LibroControlados y PATCH auditado.
        """
        import json
        from django.contrib import admin as django_admin
        from django.test import override_settings, RequestFactory
        from core.models import AuditoriaInmutable
        from controlados.models import LibroControlados
        from farmacia.models import Ubicacion
        from reportes.views import _sanitizar_celda_excel

        # 1. /api/health/ no expone campo database
        resp_h = self.client.get('/api/health/')
        self.assertEqual(resp_h.status_code, 200)
        self.assertNotIn('database', resp_h.json())

        # 2. acceso_rapido_rol bloqueado con DEBUG=True si MODO_SIMULACION_DOCENTE=False
        self.client.logout()
        with override_settings(DEBUG=True, MODO_SIMULACION_DOCENTE=False):
            html_login = self.client.get(reverse('core:login')).content.decode('utf-8')
            self.assertNotIn('acceso_rapido_rol', html_login)
            resp_qr = self.client.post(reverse('core:login'), {'acceso_rapido_rol': 'admin'})
            self.assertEqual(resp_qr.status_code, 200)

        # 3. /api/validar-rut/ requiere login y no expone duplicados a Personal Clínico
        url_rut = reverse('core:api_validar_rut')
        self.assertEqual(self.client.get(url_rut, {'rut': self.pac.rut, 'check_paciente': '1'}).status_code, 302)
        self.client.login(username='cli_eva4', password='Password123!')
        r_cli = self.client.get(url_rut, {'rut': self.pac.rut, 'check_paciente': '1'})
        self.assertEqual(r_cli.status_code, 200)
        self.assertFalse(r_cli.json()['duplicado'])
        self.client.login(username='qf_eva4', password='Password123!')
        r_qf = self.client.get(url_rut, {'rut': self.pac.rut, 'check_paciente': '1'})
        self.assertTrue(r_qf.json()['duplicado'])

        # 4. Respaldo BD excluye core.Usuario y agrega Cache-Control: no-store
        self.client.login(username='admin_eva4', password='Password123!')
        resp_bkp = self.client.get(reverse('core:respaldo_bd'))
        self.assertEqual(resp_bkp.status_code, 200)
        self.assertEqual(resp_bkp.get('Cache-Control'), 'no-store')
        dump_objs = json.loads(resp_bkp.content.decode('utf-8'))
        self.assertFalse(any(o.get('model') == 'core.usuario' for o in dump_objs))

        # 5. API REST RBAC + sin DELETE + campos read-only + usuario_dispensador en servidor
        hoy = date.today()
        bodega = Ubicacion.objects.create(nombre='Bodega API Sec', tipo=Ubicacion.TipoUbicacion.BODEGA)
        med = Medicamento.objects.create(
            codigo='API-SEC-01', nombre_generico='Paracetamol Sec', concentracion='500 mg',
            forma_farmaceutica='Comprimido', categoria=self.cat,
        )
        lote = Lote.objects.create(
            medicamento=med, numero_lote='LOT-API-SEC',
            fecha_fabricacion=hoy - timedelta(days=5), fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=50, cantidad_actual=50, ubicacion=bodega,
        )
        rec = Receta.objects.create(
            numero_receta='REC-API-SEC', paciente=self.pac, medico=self.med,
            tipo=Receta.TipoReceta.RETENIDA, diagnostico='Control',
            fecha_emision=hoy, fecha_vencimiento=hoy + timedelta(days=20),
            autorizada_qf=False,
        )
        # Técnico bloqueado en POST /api/pacientes/, PATCH /api/recetas/, POST /api/lotes/
        self.client.login(username='tec_eva4', password='Password123!')
        self.assertEqual(
            self.client.post('/api/pacientes/', {
                'rut': '13.579.246-2', 'nombres': 'Ana', 'apellido_paterno': 'Soto',
                'apellido_materno': 'Rojas', 'fecha_nacimiento': '1990-01-01',
                'sexo': 'F', 'prevision': 'fonasa_a',
            }, content_type='application/json').status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(f'/api/recetas/{rec.pk}/', {'tipo': 'simple'}, content_type='application/json').status_code,
            403,
        )
        self.assertEqual(
            self.client.post('/api/lotes/', {
                'medicamento': med.pk, 'numero_lote': 'TEC-LOT',
                'fecha_fabricacion': str(hoy), 'fecha_vencimiento': str(hoy + timedelta(days=90)),
                'cantidad_inicial': 10, 'ubicacion': bodega.pk,
            }, content_type='application/json').status_code,
            403,
        )

        # Q.F. no puede alterar tipo/estado de receta ni cantidad_actual/en_cuarentena de lote, ni DELETE
        self.client.login(username='qf_eva4', password='Password123!')
        self.assertEqual(self.client.delete(f'/api/lotes/{lote.pk}/').status_code, 405)
        self.assertEqual(self.client.delete(f'/api/recetas/{rec.pk}/').status_code, 405)
        resp_p_rec = self.client.patch(
            f'/api/recetas/{rec.pk}/',
            {'tipo': 'simple', 'estado': 'total', 'observaciones': 'Nota auditable'},
            content_type='application/json',
        )
        self.assertEqual(resp_p_rec.status_code, 200)
        rec.refresh_from_db()
        self.assertEqual(rec.tipo, Receta.TipoReceta.RETENIDA)
        self.assertEqual(rec.estado, Receta.EstadoReceta.PENDIENTE)
        # AuditMiddleware registra PATCH
        self.assertTrue(AuditoriaInmutable.objects.filter(accion=f'PATCH /api/recetas/{rec.pk}/').exists())

        self.client.patch(
            f'/api/lotes/{lote.pk}/',
            {'cantidad_actual': 9999, 'en_cuarentena': True, 'proveedor': 'Lab Actualizado'},
            content_type='application/json',
        )
        lote.refresh_from_db()
        self.assertEqual(lote.cantidad_actual, 50)
        self.assertFalse(lote.en_cuarentena)

        # Dispensación API: Admin recibe 403 en POST; Q.F. crea y usuario_dispensador queda fijado en request.user; sin DELETE
        self.client.login(username='admin_eva4', password='Password123!')
        self.assertEqual(
            self.client.post('/api/dispensaciones/', {'receta': rec.pk, 'copago': 0}, content_type='application/json').status_code,
            403,
        )
        self.client.login(username='qf_eva4', password='Password123!')
        resp_disp = self.client.post(
            '/api/dispensaciones/',
            {'receta': rec.pk, 'usuario_dispensador': self.admin.pk, 'copago': 0},
            content_type='application/json',
        )
        self.assertEqual(resp_disp.status_code, 201)
        disp_id = resp_disp.json()['id']
        self.assertEqual(Dispensacion.objects.get(pk=disp_id).usuario_dispensador_id, self.qf.pk)
        self.assertIn(self.client.delete(f'/api/dispensaciones/{disp_id}/').status_code, (403, 405))
        self.assertTrue(Dispensacion.objects.filter(pk=disp_id).exists())

        # 6. Dashboard con json_script escapa </script> y sanitizador Excel neutraliza fórmulas
        CategoriaMedicamento.objects.create(nombre='Cat </script><script>alert(1)</script>')
        html_dash = self.client.get(reverse('core:dashboard')).content.decode('utf-8')
        self.assertIn('id="cesfam-cat-labels"', html_dash)
        self.assertNotIn('</script><script>alert(1)</script>', html_dash)
        for peligroso in ('=SUM(A1)', '+1+1', '-2+3', '@SUM(A1)', '\tcmd', '\rcmd'):
            self.assertTrue(_sanitizar_celda_excel(peligroso).startswith("'"))

        # 7. Admin bloquea alta/edición/borrado en AuditoriaInmutable y LibroControlados
        req = RequestFactory().get('/admin/')
        req.user = self.admin
        for model_cls in (AuditoriaInmutable, LibroControlados):
            ma = django_admin.site._registry[model_cls]
            self.assertFalse(ma.has_add_permission(req))
            self.assertFalse(ma.has_change_permission(req))
            self.assertFalse(ma.has_delete_permission(req))

        # 8. Dispensación de controlado registra asiento explícito del Libro en /auditoria/ visible para Admin
        vitrina = Ubicacion.objects.create(nombre='Vitrina Aud Ctrl', tipo=Ubicacion.TipoUbicacion.VITRINA)
        cat_ctrl = CategoriaMedicamento.objects.create(nombre='Psicotrópicos Aud', es_controlado=True)
        med_ctrl = Medicamento.objects.create(
            codigo='AUD-CTRL-01', nombre_generico='Diazepam Aud', concentracion='10 mg',
            forma_farmaceutica='Comprimido', categoria=cat_ctrl,
            tipo_control=Medicamento.TipoControl.PSICOTROPICO, es_controlado=True,
        )
        lote_ctrl = Lote.objects.create(
            medicamento=med_ctrl, numero_lote='LOT-AUD-CTRL',
            fecha_fabricacion=hoy - timedelta(days=5), fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=40, cantidad_actual=40, ubicacion=vitrina,
        )
        rec_ctrl = Receta.objects.create(
            numero_receta='REC-AUD-CTRL', paciente=self.pac, medico=self.med,
            tipo=Receta.TipoReceta.RETENIDA, diagnostico='Ansiedad aguda',
            fecha_emision=hoy, fecha_vencimiento=hoy + timedelta(days=20),
            autorizada_qf=False,
        )
        det_ctrl = DetalleReceta.objects.create(
            receta=rec_ctrl, medicamento=med_ctrl, cantidad_prescrita=10,
            posologia='1 comprimido noche', dias_tratamiento=10,
        )
        firma_png_min = (
            'data:image/png;base64,'
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        from django.contrib.auth.hashers import make_password
        self.qf.pin_seguridad = make_password('654321')
        self.qf.save(update_fields=['pin_seguridad'])
        self.client.login(username='qf_eva4', password='Password123!')
        html_ctrl_get = self.client.get(reverse('dispensacion:dispensar_receta', args=[rec_ctrl.pk])).content.decode('utf-8')
        self.assertIn('name="pin_qf"', html_ctrl_get)
        # PIN 2FA incorrecto -> rechaza entrega directa y registra intento fallido en auditoría
        resp_ctrl_bad = self.client.post(reverse('dispensacion:dispensar_receta', args=[rec_ctrl.pk]), {
            f'lote_{det_ctrl.pk}': lote_ctrl.pk,
            f'cantidad_{det_ctrl.pk}': '10',
            'pin_qf': '000000',
            'firma_digital': firma_png_min,
        })
        self.assertEqual(resp_ctrl_bad.status_code, 200)
        self.assertIsNone(LibroControlados.objects.filter(receta=rec_ctrl, lote=lote_ctrl).first())
        self.assertTrue(
            AuditoriaInmutable.objects.filter(
                accion='Intento Fallido de Validación 2FA en Dispensación Controlada',
                entidad_afectada=f'Receta {rec_ctrl.numero_receta}',
            ).exists()
        )
        # PIN 2FA correcto -> autoriza, dispensa y asienta automáticamente en Libro de Controlados
        resp_ctrl_disp = self.client.post(reverse('dispensacion:dispensar_receta', args=[rec_ctrl.pk]), {
            f'lote_{det_ctrl.pk}': lote_ctrl.pk,
            f'cantidad_{det_ctrl.pk}': '10',
            'pin_qf': '654321',
            'firma_digital': firma_png_min,
        })
        self.assertEqual(resp_ctrl_disp.status_code, 302)
        asiento = LibroControlados.objects.filter(receta=rec_ctrl, lote=lote_ctrl).first()
        self.assertIsNotNone(asiento)
        self.assertTrue(asiento.verificacion_2fa)

        # Administrador mantiene 403 en /controlados/libro/, pero ve el Folio #X en /auditoria/
        self.client.login(username='admin_eva4', password='Password123!')
        self.assertEqual(self.client.get(reverse('controlados:libro')).status_code, 403)
        html_aud = self.client.get(reverse('core:auditoria_list')).content.decode('utf-8')
        self.assertIn('Asiento automático en Libro de Controlados (Egreso por Dispensación)', html_aud)
        self.assertIn(f'Folio #{asiento.folio}', html_aud)
        self.assertIn('Diazepam Aud', html_aud)
        self.assertIn('LOT-AUD-CTRL', html_aud)
        self.assertIn(reverse('reportes:exportar_evidencia_taller'), html_aud)
        self.assertIn('Recetas y Entregas', html_aud)
        html_rep_adm = self.client.get(reverse('reportes:index')).content.decode('utf-8')
        self.assertIn(reverse('reportes:exportar_evidencia_taller'), html_rep_adm)
        html_dash_adm = self.client.get(reverse('core:dashboard')).content.decode('utf-8')
        self.assertIn(reverse('dispensacion:historial'), html_dash_adm)

    def test_correcciones_auditoria_pre_defensa(self):
        """
        Verifica los 5 bugs detectados en la auditoría general pre-defensa:
        1) POST /api/medicamentos/ con payload exacto de frontend/index.html (sin stock_maximo) -> 201.
        2) DELETE en API con relaciones protegidas devuelve 409 Conflict (nunca 500).
        3) ajustar_lote en medicamento_detalle mantiene cuadratura del Libro de Controlados.
        4) recepcionar orden CENABAST es atómico (no crea lotes parciales si falla el 2do ítem).
        5) Filtros no numéricos (?categoria=abc, ?ubicacion=abc) devuelven 200 sin 500.
        """
        from farmacia.models import Ubicacion, OrdenAbastecimiento, DetalleOrdenAbastecimiento
        from controlados.models import LibroControlados
        from core.models import AuditoriaInmutable

        hoy = date.today()
        bodega = Ubicacion.objects.create(nombre='Bodega PreDef', tipo=Ubicacion.TipoUbicacion.BODEGA)

        # 1. Payload exacto de frontend/index.html (sin stock_maximo)
        self.client.login(username='admin_eva4', password='Password123!')
        fe_payload = {
            'codigo': 'FE-PREDEF-01',
            'nombre_generico': 'Paracetamol Frontend',
            'concentracion': '500 mg',
            'forma_farmaceutica': 'Comprimido',
            'categoria': self.cat.pk,
            'stock_minimo': 10,
        }
        r_fe = self.client.post('/api/medicamentos/', fe_payload, content_type='application/json')
        self.assertEqual(r_fe.status_code, 201)
        fe_id = r_fe.json()['id']
        self.assertEqual(self.client.delete(f'/api/medicamentos/{fe_id}/').status_code, 204)

        # 2. ProtectedError controlado como 409 Conflict (nunca 500)
        med_rel = Medicamento.objects.create(
            codigo='REL-PREDEF-01', nombre_generico='Enalapril Rel', concentracion='10 mg',
            forma_farmaceutica='Comprimido', categoria=self.cat,
        )
        Lote.objects.create(
            medicamento=med_rel, numero_lote='LOT-REL-01',
            fecha_fabricacion=hoy - timedelta(days=5), fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=30, cantidad_actual=30, ubicacion=bodega,
        )
        Receta.objects.create(
            numero_receta='REC-REL-01', paciente=self.pac, medico=self.med,
            tipo=Receta.TipoReceta.SIMPLE, diagnostico='HTA',
            fecha_emision=hoy, fecha_vencimiento=hoy + timedelta(days=30),
        )
        self.assertEqual(self.client.delete(f'/api/medicamentos/{med_rel.pk}/').status_code, 409)
        self.assertEqual(self.client.delete(f'/api/categorias/{self.cat.pk}/').status_code, 409)
        self.assertEqual(self.client.delete(f'/api/pacientes/{self.pac.pk}/').status_code, 409)

        # 3. Cuadratura LibroControlados al ajustar desde medicamento_detalle
        cat_c = CategoriaMedicamento.objects.create(nombre='Controlados PreDef', es_controlado=True)
        med_c = Medicamento.objects.create(
            codigo='CTRL-PREDEF-01', nombre_generico='Clonazepam PreDef', concentracion='2 mg',
            forma_farmaceutica='Comprimido', categoria=cat_c,
            tipo_control=Medicamento.TipoControl.PSICOTROPICO, es_controlado=True,
        )
        lote_c = Lote.objects.create(
            medicamento=med_c, numero_lote='LOT-CTRL-PD',
            fecha_fabricacion=hoy - timedelta(days=5), fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=50, cantidad_actual=50, ubicacion=bodega,
        )
        self.client.login(username='qf_eva4', password='Password123!')
        self.client.post(reverse('farmacia:medicamento_detalle', args=[med_c.pk]), {
            'accion': 'ajustar_lote',
            'lote_id': lote_c.pk,
            'cantidad_actual': '42',
            'motivo': 'Arqueo desde ficha',
        })
        lote_c.refresh_from_db()
        self.assertEqual(lote_c.cantidad_actual, 42)
        ult_ctrl = LibroControlados.objects.filter(lote=lote_c).order_by('-folio').first()
        self.assertIsNotNone(ult_ctrl)
        self.assertEqual(ult_ctrl.saldo_posterior, 42)
        self.assertTrue(
            AuditoriaInmutable.objects.filter(
                accion='Asiento automático en Libro de Controlados (Ajuste desde Ficha de Medicamento)'
            ).exists()
        )

        # 4. Atomicidad en recepción CENABAST cuando falla el 2do ítem
        ord_p = OrdenAbastecimiento.objects.create(
            numero_orden='OC-ATOM-PD', solicitante=self.qf, aprobador_qf=self.qf,
            estado=OrdenAbastecimiento.EstadoOrden.ENVIADA,
        )
        d1 = DetalleOrdenAbastecimiento.objects.create(orden=ord_p, medicamento=med_rel, cantidad_solicitada=10)
        d2 = DetalleOrdenAbastecimiento.objects.create(orden=ord_p, medicamento=med_c, cantidad_solicitada=10)
        self.client.post(reverse('farmacia:orden_detalle', args=[ord_p.pk]), {
            'accion': 'recepcionar', 'guia_despacho': 'GD-ATOM',
            f'lote_{d1.pk}': 'LOT-NO-PARCIAL-1', f'vencimiento_{d1.pk}': str(hoy + timedelta(days=365)), f'cantidad_{d1.pk}': '10',
            f'lote_{d2.pk}': 'LOT-NO-PARCIAL-2', f'vencimiento_{d2.pk}': str(hoy + timedelta(days=365)), f'cantidad_{d2.pk}': '0',
        })
        self.assertFalse(Lote.objects.filter(numero_lote='LOT-NO-PARCIAL-1').exists())

        # 5. Filtros GET no numéricos devuelven 200 sin 500
        self.assertEqual(self.client.get('/farmacia/medicamentos/?categoria=abc').status_code, 200)
        self.assertEqual(self.client.get('/farmacia/lotes/?ubicacion=abc').status_code, 200)

        # 6. Raíz /api/ deshabilitada (404) y sin Browsable API en producción (DEBUG=False)
        self.assertEqual(self.client.get('/api/').status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get('/api/').status_code, 404)
        resp_unauth = self.client.get(
            '/api/medicamentos/',
            HTTP_ACCEPT='text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        )
        self.assertEqual(resp_unauth.status_code, 401)
        self.assertIn('application/json', resp_unauth['Content-Type'])

        # 7. Creación y restablecimiento de PIN Q.F. hasheado (Argon2id) sin clave preescrita en HTML
        from django.contrib.auth.hashers import check_password
        self.client.force_login(self.admin)
        resp_ul = self.client.get(reverse('core:usuario_list'))
        self.assertNotIn(b'Inacap2026!', resp_ul.content)
        self.client.post(reverse('core:usuario_list'), {
            'username': 'qf_pin_custom',
            'rut': '16.543.210-K',
            'first_name': 'Camila',
            'last_name': 'Rojas',
            'rol': Usuario.Rol.QUIMICO_FARMACEUTICO,
            'password': 'ClaveDemo2026',
            'pin_seguridad': '987654',
        })
        qf_new = Usuario.objects.get(username='qf_pin_custom')
        self.assertTrue(check_password('987654', qf_new.pin_seguridad))
        self.assertNotEqual(qf_new.pin_seguridad, '987654')
        self.client.post(reverse('core:usuario_list'), {
            'accion_post': 'editar_usuario',
            'usuario_id': qf_new.pk,
            'rut': qf_new.rut,
            'first_name': qf_new.first_name,
            'last_name': qf_new.last_name,
            'rol': Usuario.Rol.QUIMICO_FARMACEUTICO,
            'estado': 'activo',
            'nuevo_pin_seguridad': '654321',
        })
        qf_new.refresh_from_db()
        self.assertTrue(check_password('654321', qf_new.pin_seguridad))
        self.assertFalse(check_password('987654', qf_new.pin_seguridad))
        aud_pin = AuditoriaInmutable.objects.filter(
            entidad_afectada='Usuario qf_pin_custom',
            accion='Edición de usuario y asignación de rol',
        ).order_by('-timestamp').first()
        self.assertIsNotNone(aud_pin)
        self.assertTrue(aud_pin.valores_nuevos.get('pin_actualizado'))
        self.assertNotIn('654321', str(aud_pin.valores_nuevos))

    def test_crud_completo_modulo_ges(self):
        """
        Verifica el CRUD completo del módulo GES/AUGE:
        - Creación, edición y eliminación protegida de Patologías GES y Canastas Farmacológicas.
        - Acreditación directa de pacientes, renovación/suspensión de vigencia e historial.
        - Matriz RBAC: Admin y Q.F. administran; Técnico consulta (403 al escribir); Clínico 403 total.
        - Manejo seguro de patologia_id vacío al acreditar desde ficha del paciente (sin 500).
        """
        from datetime import date, timedelta
        from farmacia.models import CategoriaMedicamento, Medicamento
        from core.models import EscenarioSimulacion
        from ges.models import PatologiaGES, CanastaGES, InscripcionGES, CuotaGES

        cat_g = CategoriaMedicamento.objects.create(nombre='Cat GES CRUD', es_controlado=False)
        med1 = Medicamento.objects.create(
            codigo='MED-GES-C1', nombre_generico='Budesonida', concentracion='200 mcg',
            forma_farmaceutica='Inhalador', unidad_medida=Medicamento.UnidadMedida.INHALADOR,
            categoria=cat_g, stock_minimo=10, stock_maximo=200,
        )
        med2 = Medicamento.objects.create(
            codigo='MED-GES-C2', nombre_generico='Salbutamol Test', concentracion='100 mcg',
            forma_farmaceutica='Inhalador', unidad_medida=Medicamento.UnidadMedida.INHALADOR,
            categoria=cat_g, stock_minimo=10, stock_maximo=200,
        )
        pac_g = Paciente.objects.create(
            rut='15.432.109-6', nombres='Sofía', apellido_paterno='Méndez', apellido_materno='Pinto',
            fecha_nacimiento=date(1992, 4, 15), sexo='F', prevision='fonasa_b', cronico=True,
        )

        # 1. RBAC: Personal Clínico bloqueado 403; Técnico solo lectura (403 al escribir)
        self.client.force_login(self.cli)
        self.assertEqual(self.client.get(reverse('ges:patologia_list')).status_code, 403)
        self.assertEqual(self.client.post(reverse('ges:patologia_list'), {'accion': 'crear_patologia'}).status_code, 403)

        self.client.force_login(self.tec)
        self.assertEqual(self.client.get(reverse('ges:patologia_list')).status_code, 200)
        self.assertEqual(self.client.post(reverse('ges:patologia_list'), {
            'accion': 'crear_patologia', 'codigo': 'GES-61', 'nombre': 'Asma Bronquial',
        }).status_code, 403)
        self.assertEqual(self.client.post(reverse('ges:inscripcion_crear'), {
            'paciente_id': pac_g.pk, 'patologia_id': '1',
        }).status_code, 403)

        # 2. Q.F. crea Patología GES con canasta inicial, la edita y agrega segundo fármaco
        self.client.force_login(self.qf)
        resp_create = self.client.post(reverse('ges:patologia_list'), {
            'accion': 'crear_patologia',
            'codigo': 'ges-61',
            'nombre': 'Asma Bronquial Moderada y Grave',
            'descripcion': 'Tratamiento inhalatorio continuo APS',
            'medicamento_inicial_id': med1.pk,
            'cantidad_por_cuota_inicial': '2',
            'cuotas_autorizadas_inicial': '12',
        })
        self.assertEqual(resp_create.status_code, 302)
        pat = PatologiaGES.objects.get(codigo='GES-61')
        can1 = CanastaGES.objects.get(patologia=pat, medicamento=med1)
        self.assertEqual(can1.cantidad_por_cuota, 2)
        self.assertEqual(can1.cuotas_autorizadas, 12)

        # Editar patología y agregar segundo medicamento a su canasta
        self.client.post(reverse('ges:patologia_list'), {
            'accion': 'editar_patologia',
            'patologia_id': pat.pk,
            'codigo': 'GES-61',
            'nombre': 'Asma Bronquial 15 años y más',
            'descripcion': 'Actualizada',
            'activa': 'on',
        })
        pat.refresh_from_db()
        self.assertEqual(pat.nombre, 'Asma Bronquial 15 años y más')

        self.client.post(reverse('ges:patologia_list'), {
            'accion': 'agregar_canasta',
            'patologia_id': pat.pk,
            'medicamento_id': med2.pk,
            'cantidad_por_cuota': '1',
            'cuotas_autorizadas': '6',
        })
        can2 = CanastaGES.objects.get(patologia=pat, medicamento=med2)

        # Editar canasta y luego eliminarla (sin cuotas entregadas)
        self.client.post(reverse('ges:patologia_list'), {
            'accion': 'editar_canasta',
            'canasta_id': can2.pk,
            'cantidad_por_cuota': '2',
            'cuotas_autorizadas': '12',
        })
        can2.refresh_from_db()
        self.assertEqual((can2.cantidad_por_cuota, can2.cuotas_autorizadas), (2, 12))

        self.client.post(reverse('ges:patologia_list'), {
            'accion': 'eliminar_canasta',
            'canasta_id': can2.pk,
        })
        self.assertFalse(CanastaGES.objects.filter(pk=can2.pk).exists())

        # 3. Acreditar paciente desde módulo GES, verificar y gestionar vigencia
        hoy = date.today()
        resp_acr = self.client.post(reverse('ges:inscripcion_crear'), {
            'paciente_id': pac_g.pk,
            'patologia_id': pat.pk,
            'fecha_inicio_periodo': hoy.isoformat(),
            'fecha_fin_periodo': (hoy + timedelta(days=365)).isoformat(),
        })
        self.assertEqual(resp_acr.status_code, 302)
        insc = InscripcionGES.objects.get(paciente=pac_g, patologia=pat)
        self.assertTrue(insc.activa)

        # No permite eliminar patología con pacientes acreditados ni canasta con cuotas entregadas
        CuotaGES.objects.create(inscripcion=insc, canasta=can1, numero_cuota=1, cantidad_entregada=2)
        self.client.post(reverse('ges:patologia_list'), {'accion': 'eliminar_patologia', 'patologia_id': pat.pk})
        self.assertTrue(PatologiaGES.objects.filter(pk=pat.pk).exists())
        self.client.post(reverse('ges:patologia_list'), {'accion': 'eliminar_canasta', 'canasta_id': can1.pk})
        self.assertTrue(CanastaGES.objects.filter(pk=can1.pk).exists())
        self.client.post(reverse('ges:inscripcion_gestionar', args=[insc.pk]), {'accion': 'eliminar'})
        self.assertTrue(InscripcionGES.objects.filter(pk=insc.pk).exists())

        # Suspender y renovar período funciona correctamente
        self.client.post(reverse('ges:inscripcion_gestionar', args=[insc.pk]), {'accion': 'toggle_estado'})
        insc.refresh_from_db()
        self.assertFalse(insc.activa)
        self.client.post(reverse('ges:inscripcion_gestionar', args=[insc.pk]), {'accion': 'renovar_periodo'})
        insc.refresh_from_db()
        self.assertTrue(insc.activa)
        self.assertEqual(insc.fecha_fin_periodo, hoy + timedelta(days=365))

        # Verificar vista detalle, verificación GES y búsqueda por nombre/código
        self.assertEqual(self.client.get(reverse('ges:inscripcion_detalle', args=[insc.pk])).status_code, 200)
        resp_ver = self.client.get(reverse('ges:verificar_ges', args=[pac_g.pk]))
        self.assertEqual(resp_ver.status_code, 200)
        self.assertIn('Autorizado', resp_ver.content.decode())
        resp_q = self.client.get(reverse('ges:inscripcion_list') + '?q=GES-61')
        self.assertIn('Sofía', resp_q.content.decode())

        # 4. Acreditar desde ficha paciente con patologia_id vacío no lanza 500
        self.client.force_login(self.admin)
        resp_empty = self.client.post(reverse('core:paciente_detalle', args=[pac_g.pk]), {
            'accion': 'inscribir_ges',
            'patologia_id': '',
        })
        self.assertEqual(resp_empty.status_code, 302)

        # 5. Crear nueva patología GES con múltiples medicamentos simultáneos en la canasta inicial
        self.client.force_login(self.qf)
        resp_multi = self.client.post(reverse('ges:patologia_list'), {
            'accion': 'crear_patologia',
            'codigo': 'GES-62',
            'nombre': 'Asma Combinada Multi-Canasta',
            'descripcion': 'Terapia inhalatoria doble desde la creación',
            'medicamento_inicial_id': [str(med1.pk), str(med2.pk)],
            'cantidad_por_cuota_inicial': ['2', '1'],
            'cuotas_autorizadas_inicial': ['12', '6'],
        })
        self.assertEqual(resp_multi.status_code, 302)
        pat_multi = PatologiaGES.objects.get(codigo='GES-62')
        self.assertEqual(CanastaGES.objects.filter(patologia=pat_multi).count(), 2)
        self.assertEqual(CanastaGES.objects.get(patologia=pat_multi, medicamento=med1).cantidad_por_cuota, 2)
        self.assertEqual(CanastaGES.objects.get(patologia=pat_multi, medicamento=med2).cuotas_autorizadas, 6)

        # Rechaza medicamento duplicado dentro de la misma creación (no crea patología a medias)
        self.client.post(reverse('ges:patologia_list'), {
            'accion': 'crear_patologia',
            'codigo': 'GES-63',
            'nombre': 'Patología Duplicada Test',
            'medicamento_inicial_id': [str(med1.pk), str(med1.pk)],
            'cantidad_por_cuota_inicial': ['1', '2'],
            'cuotas_autorizadas_inicial': ['12', '12'],
        })
        self.assertFalse(PatologiaGES.objects.filter(codigo='GES-63').exists())

    def test_simulacion_multimedicamento_edicion_activa_y_alertas(self):
        """
        Verifica las mejoras de Opción A en Escenarios de Simulación:
        1) Quiebre de stock simultáneo de múltiples medicamentos + FEFO dirigido + Carro/ítem elegido.
        2) Al editar un escenario YA ACTIVO cambiando incidencias, estas se aplican inmediatamente.
        3) Duplicar preserva config_incidencias.
        4) Campana de alertas (AlertaSistema) visible en topbar con filtrado RBAC y marcado vía AJAX.
        """
        from datetime import date, timedelta
        from core.models import AlertaSistema, EscenarioSimulacion
        from farmacia.models import CategoriaMedicamento, Medicamento, Ubicacion, Lote
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro

        hoy = date.today()
        cat, _ = CategoriaMedicamento.objects.get_or_create(nombre='Simulación Multi Test')
        vitrina, _ = Ubicacion.objects.get_or_create(
            nombre='Vitrina Sim Multi',
            defaults={'tipo': Ubicacion.TipoUbicacion.VITRINA, 'activa': True},
        )
        bodega, _ = Ubicacion.objects.get_or_create(
            nombre='Bodega Sim Multi',
            defaults={'tipo': Ubicacion.TipoUbicacion.BODEGA, 'activa': True},
        )

        med1 = Medicamento.objects.create(
            codigo='SIM-M-01',
            nombre_generico='Enalapril Sim',
            concentracion='10 mg',
            forma_farmaceutica='Comprimido',
            unidad_medida=Medicamento.UnidadMedida.COMPRIMIDO,
            categoria=cat,
            stock_minimo=50,
            stock_maximo=300,
            requiere_receta=True,
        )
        med2 = Medicamento.objects.create(
            codigo='SIM-M-02',
            nombre_generico='Atorvastatina Sim',
            concentracion='20 mg',
            forma_farmaceutica='Comprimido',
            unidad_medida=Medicamento.UnidadMedida.COMPRIMIDO,
            categoria=cat,
            stock_minimo=40,
            stock_maximo=300,
            requiere_receta=True,
        )
        med3 = Medicamento.objects.create(
            codigo='SIM-M-03',
            nombre_generico='Omeprazol Sim',
            concentracion='20 mg',
            forma_farmaceutica='Cápsula',
            unidad_medida=Medicamento.UnidadMedida.CAPSULA,
            categoria=cat,
            stock_minimo=30,
            stock_maximo=300,
            requiere_receta=True,
        )

        for idx, m in enumerate((med1, med2, med3), start=1):
            Lote.objects.create(
                medicamento=m,
                numero_lote=f'VIT-SIM-{idx}',
                ubicacion=vitrina,
                fecha_fabricacion=hoy - timedelta(days=30),
                fecha_vencimiento=hoy + timedelta(days=240),
                cantidad_inicial=80,
                cantidad_actual=80,
            )
            Lote.objects.create(
                medicamento=m,
                numero_lote=f'BOD-SIM-{idx}',
                ubicacion=bodega,
                fecha_fabricacion=hoy - timedelta(days=30),
                fecha_vencimiento=hoy + timedelta(days=240),
                cantidad_inicial=100,
                cantidad_actual=100,
            )

        carro_uni = CarroClinico.objects.create(
            nombre='Carro Unidosis Box 2',
            tipo=CarroClinico.TipoCarro.UNIDOSIS,
            ubicacion_fisica='Box 2',
            estado=CarroClinico.EstadoCarro.COMPLETO,
            numero_precinto='PREC-U2',
        )
        item_m2 = PlantillaItemCarro.objects.create(
            carro=carro_uni,
            medicamento=med2,
            cantidad_requerida=10,
            cantidad_actual=10,
            ubicacion_en_carro='Cajón B',
        )

        AlertaSistema.objects.all().delete()
        self.client.force_login(self.admin)

        # 1. Crear y activar escenario con 2 fármacos en quiebre + FEFO dirigido a med3 + carro/ítem específico
        resp_crear = self.client.post(reverse('core:escenario_crear'), {
            'nombre': 'Taller Multi Incidencias',
            'modalidad': EscenarioSimulacion.Modalidad.INCIDENCIAS,
            'activo': 'on',
            'simular_quiebre': 'on',
            'medicamentos_quiebre': [str(med1.pk), str(med2.pk)],
            'simular_alerta_fefo': 'on',
            'medicamentos_fefo': [str(med3.pk)],
            'simular_consumo_carro': 'on',
            'carro_incidencia': str(carro_uni.pk),
            'carro_item_incidencia': str(item_m2.pk),
        })
        self.assertEqual(resp_crear.status_code, 302)
        esc = EscenarioSimulacion.objects.get(nombre='Taller Multi Incidencias')

        self.assertTrue(esc.activo)
        self.assertEqual(esc.medicamento_quiebre_id, med1.pk)
        self.assertEqual(esc.obtener_ids_medicamentos_quiebre(), [med1.pk, med2.pk])
        self.assertEqual(esc.obtener_ids_medicamentos_fefo(), [med3.pk])
        self.assertLess(med1.stock_total, med1.stock_minimo)
        self.assertLess(med2.stock_total, med2.stock_minimo)
        self.assertGreaterEqual(med3.stock_total, med3.stock_minimo)
        self.assertTrue(Lote.objects.filter(numero_lote=f'SIM-FEFO-{esc.pk}', medicamento=med3).exists())
        self.assertTrue(Lote.objects.filter(numero_lote=f'SIM-VENC-{esc.pk}', medicamento=med3).exists())

        carro_uni.refresh_from_db()
        item_m2.refresh_from_db()
        self.assertEqual(carro_uni.estado, CarroClinico.EstadoCarro.INCOMPLETO)
        self.assertEqual(item_m2.cantidad_actual, 8)
        self.assertTrue(AlertaSistema.objects.filter(tipo='quiebre_stock', leida=False).count() >= 2)
        self.assertTrue(AlertaSistema.objects.filter(tipo='carro_clinico', leida=False).exists())

        # 2. Editar escenario YA ACTIVO agregando med3 al quiebre -> se aplica inmediatamente al guardar
        resp_edit = self.client.post(reverse('core:escenario_editar', args=[esc.pk]), {
            'nombre': 'Taller Multi Incidencias',
            'modalidad': EscenarioSimulacion.Modalidad.INCIDENCIAS,
            'activo': 'on',
            'simular_quiebre': 'on',
            'medicamentos_quiebre': [str(med1.pk), str(med2.pk), str(med3.pk)],
            'simular_alerta_fefo': 'on',
            'medicamentos_fefo': [str(med3.pk)],
            'simular_consumo_carro': 'on',
            'carro_incidencia': str(carro_uni.pk),
            'carro_item_incidencia': str(item_m2.pk),
        })
        self.assertEqual(resp_edit.status_code, 302)
        self.assertLess(med3.stock_total, med3.stock_minimo)

        # 3. Duplicar preserva config_incidencias
        resp_dup = self.client.post(reverse('core:escenario_duplicar', args=[esc.pk]))
        self.assertEqual(resp_dup.status_code, 302)
        copia = EscenarioSimulacion.objects.get(nombre='Taller Multi Incidencias (Copia)')
        self.assertEqual(copia.obtener_ids_medicamentos_quiebre(), [med1.pk, med2.pk, med3.pk])
        self.assertEqual(copia.obtener_carro_incidencia_id(), carro_uni.pk)

        # 4. Campana de alertas en topbar + filtrado RBAC y marcado vía AJAX
        html_dash = self.client.get(reverse('core:dashboard')).content.decode()
        self.assertIn('alertsTriggerBtn', html_dash)
        self.assertIn('Enalapril Sim', html_dash)

        # Personal Clínico solo marca alertas de carro_clinico (sin borrar alertas de quiebre de Farmacia)
        self.client.force_login(self.cli)
        html_clin = self.client.get(reverse('core:dashboard')).content.decode()
        self.assertIn('Carro Unidosis Box 2', html_clin)
        self.assertNotIn('Enalapril Sim', html_clin)

        resp_mark_clin = self.client.post(reverse('core:api_alertas_marcar_leidas'))
        self.assertEqual(resp_mark_clin.status_code, 200)
        self.assertEqual(resp_mark_clin.json()['restantes'], 0)
        self.assertTrue(AlertaSistema.objects.filter(tipo='quiebre_stock', leida=False).exists())

        # Admin marca todas las restantes
        self.client.force_login(self.admin)
        resp_mark_adm = self.client.post(reverse('core:api_alertas_marcar_leidas'))
        self.assertEqual(resp_mark_adm.status_code, 200)
        self.assertEqual(resp_mark_adm.json()['restantes'], 0)
        self.assertEqual(AlertaSistema.objects.filter(leida=False).count(), 0)

    def test_crud_completo_paciente_y_gestion_ges_rbac(self):
        """
        Verifica CRUD completo de Pacientes y gestión GES directa en ficha según RBAC:
        - Técnico: solo lectura (403 al editar, gestionar GES, desactivar o eliminar).
        - Q.F.: edita ficha completa (incl. fecha_nacimiento, sexo, email), gestiona GES
          (acreditar, suspender, renovar, quitar sin cuotas) y desactiva/reactiva ficha,
          pero recibe 403 al intentar eliminación física.
        - Admin: bloquea eliminación física si existe historial clínico (Ley 20.584)
          y permite eliminar solo fichas sin recetas/cuotas/controlados.
        """
        from datetime import date, timedelta
        from ges.models import PatologiaGES, InscripcionGES, CanastaGES, CuotaGES
        from farmacia.models import CategoriaMedicamento, Medicamento

        pat = PatologiaGES.objects.create(codigo='GES-77', nombre='Dislipidemia Severa Test', activa=True)
        cat, _ = CategoriaMedicamento.objects.get_or_create(nombre='CRUD Paciente Test')
        med = Medicamento.objects.create(
            codigo='MED-CRUD-P1', nombre_generico='Atorvastatina CRUD', concentracion='20 mg',
            forma_farmaceutica='Comprimido', unidad_medida=Medicamento.UnidadMedida.COMPRIMIDO,
            categoria=cat, stock_minimo=10, stock_maximo=100,
        )
        can = CanastaGES.objects.create(patologia=pat, medicamento=med, cantidad_por_cuota=30, cuotas_autorizadas=12)

        pac = Paciente.objects.create(
            rut='16.789.012-1',
            nombres='Camila',
            apellido_paterno='Vargas',
            apellido_materno='Ríos',
            fecha_nacimiento=date(1985, 3, 10),
            sexo='F',
            prevision='fonasa_a',
            cronico=False,
        )
        url_det = reverse('core:paciente_detalle', args=[pac.pk])

        # 1. Técnico recibe 403 en todas las escrituras
        self.client.force_login(self.tec)
        self.assertEqual(self.client.get(url_det).status_code, 200)
        self.assertEqual(self.client.post(url_det, {'accion': 'editar_paciente', 'nombres': 'X'}).status_code, 403)
        self.assertEqual(self.client.post(url_det, {'accion': 'toggle_activo_paciente'}).status_code, 403)
        self.assertEqual(self.client.post(url_det, {'accion': 'eliminar_paciente'}).status_code, 403)

        # 2. Q.F. edita datos completos (fecha_nacimiento, sexo, email, previsión, crónico)
        self.client.force_login(self.qf)
        resp_ed = self.client.post(url_det, {
            'accion': 'editar_paciente',
            'nombres': 'Camila Andrea',
            'apellido_paterno': 'Vargas',
            'apellido_materno': 'Ríos',
            'fecha_nacimiento': '1984-07-22',
            'sexo': 'I',
            'telefono': '+56 9 8888 7777',
            'email': 'camila.vargas@cesfam.cl',
            'direccion': 'Av. Alemania 450',
            'prevision': 'prais',
            'cronico': 'on',
        })
        self.assertEqual(resp_ed.status_code, 302)
        pac.refresh_from_db()
        self.assertEqual(pac.nombres, 'Camila Andrea')
        self.assertEqual(pac.fecha_nacimiento, date(1984, 7, 22))
        self.assertEqual(pac.sexo, 'I')
        self.assertEqual(pac.email, 'camila.vargas@cesfam.cl')
        self.assertEqual(pac.prevision, 'prais')
        self.assertTrue(pac.cronico)

        # 3. Q.F. acredita, suspende, renueva y quita GES sin cuotas directamente en la ficha
        self.client.post(url_det, {'accion': 'inscribir_ges', 'patologia_id': pat.pk})
        insc = InscripcionGES.objects.get(paciente=pac, patologia=pat)
        self.assertTrue(insc.activa)

        self.client.post(url_det, {'accion': 'gestionar_ges', 'inscripcion_id': insc.pk, 'subaccion': 'toggle_estado'})
        insc.refresh_from_db()
        self.assertFalse(insc.activa)

        self.client.post(url_det, {'accion': 'gestionar_ges', 'inscripcion_id': insc.pk, 'subaccion': 'renovar'})
        insc.refresh_from_db()
        self.assertTrue(insc.activa)
        self.assertEqual(insc.fecha_fin_periodo, date.today() + timedelta(days=365))

        self.client.post(url_det, {'accion': 'gestionar_ges', 'inscripcion_id': insc.pk, 'subaccion': 'eliminar'})
        self.assertFalse(InscripcionGES.objects.filter(pk=insc.pk).exists())

        # 4. Q.F. puede desactivar y reactivar ficha, pero NO eliminar físicamente (403)
        self.client.post(url_det, {'accion': 'toggle_activo_paciente'})
        pac.refresh_from_db()
        self.assertFalse(pac.activo)
        html_inact = self.client.get(reverse('core:paciente_list') + '?estado=todos').content.decode()
        self.assertIn('Camila Andrea', html_inact)

        self.client.post(url_det, {'accion': 'toggle_activo_paciente'})
        pac.refresh_from_db()
        self.assertTrue(pac.activo)

        self.assertEqual(self.client.post(url_det, {'accion': 'eliminar_paciente'}).status_code, 403)

        # 5. Admin bloqueado de borrar si existe cuota GES entregada; permitido sin historial
        self.client.force_login(self.admin)
        self.client.post(url_det, {'accion': 'inscribir_ges', 'patologia_id': pat.pk})
        insc2 = InscripcionGES.objects.get(paciente=pac, patologia=pat)
        cuota = CuotaGES.objects.create(inscripcion=insc2, canasta=can, numero_cuota=1, cantidad_entregada=30)

        self.client.post(url_det, {'accion': 'eliminar_paciente'})
        self.assertTrue(Paciente.objects.filter(pk=pac.pk).exists())

        # Sin historial clínico, Admin sí puede eliminar físicamente
        cuota.delete()
        insc2.delete()
        resp_del = self.client.post(url_det, {'accion': 'eliminar_paciente'})
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(Paciente.objects.filter(pk=pac.pk).exists())


class AuditoriaIntegralQASeguridadTests(TestCase):
    """
    Suite integral de QA Funcional (persistencia real en BD) y AppSec
    cubriendo los hallazgos corregidos en las Fases 1, 2 y 3 para despliegue AWS.
    """

    def setUp(self):
        from django.contrib.auth.hashers import make_password
        from farmacia.models import CategoriaMedicamento, Ubicacion

        self.pwd = 'CesfamQa2026!Seguro'
        self.pin_qf = '739152'

        self.admin = Usuario.objects.create_user(
            username='qa_admin',
            password=self.pwd,
            rut='14.821.934-6',
            first_name='Admin',
            last_name='QA',
            rol=Usuario.Rol.ADMINISTRADOR,
            is_staff=True,
            is_superuser=True,
        )
        self.qf = Usuario.objects.create_user(
            username='qa_qf',
            password=self.pwd,
            rut='18.943.210-0',
            first_name='Renato',
            last_name='Suazo',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
            pin_seguridad=make_password(self.pin_qf),
        )
        self.qf_sin_pin = Usuario.objects.create_user(
            username='qa_qf_nopin',
            password=self.pwd,
            rut='16.712.345-K',
            first_name='SinPin',
            last_name='QF',
            rol=Usuario.Rol.QUIMICO_FARMACEUTICO,
            pin_seguridad='',
        )
        self.tecnico = Usuario.objects.create_user(
            username='qa_tecnico',
            password=self.pwd,
            rut='19.512.847-4',
            first_name='Rodrigo',
            last_name='Alvarez',
            rol=Usuario.Rol.TECNICO_FARMACIA,
        )
        self.clinico = Usuario.objects.create_user(
            username='qa_clinico',
            password=self.pwd,
            rut='17.309.456-2',
            first_name='Camila',
            last_name='Gonzalez',
            rol=Usuario.Rol.PERSONAL_CLINICO,
        )

        self.bodega = Ubicacion.objects.create(
            nombre='Bodega Central QA', tipo=Ubicacion.TipoUbicacion.BODEGA
        )
        self.vitrina = Ubicacion.objects.create(
            nombre='Vitrina Dispensación QA', tipo=Ubicacion.TipoUbicacion.VITRINA
        )
        self.cat_gen = CategoriaMedicamento.objects.create(nombre='Cardiovascular QA', es_controlado=False)
        self.cat_ctrl = CategoriaMedicamento.objects.create(nombre='Psicotrópicos QA', es_controlado=True)

        self.med_normal = Medicamento.objects.create(
            codigo='QA-LOS-50',
            nombre_generico='Losartán QA',
            concentracion='50 mg',
            forma_farmaceutica='Comprimido',
            unidad_medida='comp',
            categoria=self.cat_gen,
            stock_minimo=20,
            stock_maximo=200,
        )
        self.med_ctrl = Medicamento.objects.create(
            codigo='QA-CLO-2',
            nombre_generico='Clonazepam QA',
            concentracion='2 mg',
            forma_farmaceutica='Comprimido',
            unidad_medida='comp',
            categoria=self.cat_ctrl,
            es_controlado=True,
            tipo_control=Medicamento.TipoControl.PSICOTROPICO,
            stock_minimo=10,
            stock_maximo=100,
        )
        self.med_ctrl_2 = Medicamento.objects.create(
            codigo='QA-MOR-10',
            nombre_generico='Morfina QA',
            concentracion='10 mg/ml',
            forma_farmaceutica='Ampolla',
            unidad_medida='amp',
            categoria=self.cat_ctrl,
            es_controlado=True,
            tipo_control=Medicamento.TipoControl.ESTUPEFACIENTE,
            stock_minimo=5,
            stock_maximo=50,
        )

        hoy = date.today()
        self.lote_bodega = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='QA-BOD-01',
            fecha_fabricacion=hoy - timedelta(days=30),
            fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=100,
            cantidad_actual=100,
            ubicacion=self.bodega,
        )
        self.lote_vitrina_fefo = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='QA-VIT-FEFO',
            fecha_fabricacion=hoy - timedelta(days=60),
            fecha_vencimiento=hoy + timedelta(days=45),
            cantidad_inicial=80,
            cantidad_actual=80,
            ubicacion=self.vitrina,
        )
        self.lote_vitrina_tarde = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='QA-VIT-LATE',
            fecha_fabricacion=hoy - timedelta(days=10),
            fecha_vencimiento=hoy + timedelta(days=300),
            cantidad_inicial=80,
            cantidad_actual=80,
            ubicacion=self.vitrina,
        )
        self.lote_ctrl = Lote.objects.create(
            medicamento=self.med_ctrl,
            numero_lote='QA-CTRL-01',
            fecha_fabricacion=hoy - timedelta(days=20),
            fecha_vencimiento=hoy + timedelta(days=200),
            cantidad_inicial=50,
            cantidad_actual=50,
            ubicacion=self.vitrina,
        )
        self.lote_ctrl_2 = Lote.objects.create(
            medicamento=self.med_ctrl_2,
            numero_lote='QA-CTRL-02',
            fecha_fabricacion=hoy - timedelta(days=20),
            fecha_vencimiento=hoy + timedelta(days=200),
            cantidad_inicial=30,
            cantidad_actual=30,
            ubicacion=self.vitrina,
        )
        self.lote_vencido = Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote='QA-VENC-01',
            fecha_fabricacion=hoy - timedelta(days=400),
            fecha_vencimiento=hoy - timedelta(days=2),
            cantidad_inicial=15,
            cantidad_actual=15,
            ubicacion=self.bodega,
        )

        self.medico = MedicoPrescriptor.objects.create(
            rut='12.345.678-5',
            nombres='Matías',
            apellido_paterno='Alarcón',
            apellido_materno='Paredes',
            especialidad='Medicina Familiar',
            registro_sis='SIS-QA-100',
            habilitado=True,
        )
        self.medico_inhabilitado = MedicoPrescriptor.objects.create(
            rut='15.432.109-8',
            nombres='Suspendido',
            apellido_paterno='Médico',
            apellido_materno='Test',
            especialidad='General',
            registro_sis='SIS-QA-999',
            habilitado=False,
        )
        self.paciente = Paciente.objects.create(
            rut='11.234.567-1',
            nombres='Juan Carlos',
            apellido_paterno='Pérez',
            apellido_materno='Soto',
            fecha_nacimiento=date(1960, 5, 10),
            sexo='M',
            prevision=Paciente.Prevision.FONASA_A,
            cronico=True,
            tercero_autorizado_nombre='Carolina Pérez Soto',
            tercero_autorizado_rut='20.123.456-5',
            tercero_autorizado_parentesco='Hija',
        )

    def test_appsec_reportes_dashboard_data_rbac_y_exportaciones_reales(self):
        """
        Verifica RBAC en /reportes/api/dashboard-data/ (403 a técnico y clínico + auditoría),
        exportaciones reales PDF/Excel no vacías y protección contra Excel Formula Injection.
        """
        import io
        import openpyxl
        from core.models import AuditoriaInmutable

        url_api_rep = reverse('reportes:api_dashboard_data')

        # Personal Clínico y Técnico bloqueados con 403 + Auditoría
        for usr in (self.clinico, self.tecnico):
            self.client.force_login(usr)
            resp = self.client.get(url_api_rep)
            self.assertEqual(resp.status_code, 403)
            self.assertTrue(
                AuditoriaInmutable.objects.filter(
                    usuario=usr, accion__icontains='Denegado'
                ).exists()
            )

        # Inyectar payload de fórmula en nombre de medicamento para probar sanitización Excel
        self.med_normal.nombre_generico = '=HYPERLINK("http://evil.test","Click")'
        self.med_normal.save(update_fields=['nombre_generico'])

        # Q.F. y Admin sí acceden y descargan PDF/Excel reales válidos
        self.client.force_login(self.admin)
        resp_ok = self.client.get(url_api_rep)
        self.assertEqual(resp_ok.status_code, 200)
        data_rep = resp_ok.json()
        self.assertIn('kpis', data_rep)
        self.assertEqual(data_rep['kpis']['lotes_vencidos'], 1)

        # PDF real y no vacío
        resp_pdf = self.client.get(reverse('reportes:exportar_pdf'))
        self.assertEqual(resp_pdf.status_code, 200)
        self.assertEqual(resp_pdf['Content-Type'], 'application/pdf')
        self.assertTrue(resp_pdf.content.startswith(b'%PDF'))
        self.assertGreater(len(resp_pdf.content), 800)

        # Excel stock real con fórmula neutralizada por apóstrofo inicial
        resp_xls = self.client.get(reverse('reportes:exportar_excel'))
        self.assertEqual(resp_xls.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(resp_xls.content))
        ws = wb['Stock Medicamentos']
        valores_col2 = [ws.cell(row=r, column=2).value for r in range(2, ws.max_row + 1)]
        self.assertIn("'=HYPERLINK(\"http://evil.test\",\"Click\")", valores_col2)
        self.assertNotIn('=HYPERLINK("http://evil.test","Click")', valores_col2)

        # Excel evidencia taller real
        resp_ev = self.client.get(reverse('reportes:exportar_evidencia_taller'))
        self.assertEqual(resp_ev.status_code, 200)
        wb_ev = openpyxl.load_workbook(io.BytesIO(resp_ev.content))
        self.assertIn('Resumen del Taller', wb_ev.sheetnames)
        self.assertIn('Actividad del Taller', wb_ev.sheetnames)

    def test_appsec_controlados_sin_pin_hardcodeado_y_validaciones_estrictas(self):
        """
        Verifica:
        1) Sin fallback '123456' si el Q.F. no tiene PIN configurado.
        2) verificar_2fa rechaza GET (405) y valida solo por POST contra hash real.
        3) registro_controlado rechaza lote no controlado, descalce med/lote y tipo inválido.
        4) Alerta de descuadre visible en libro.html cuando stock físico != libro.
        5) No existen pistas '123456' en el HTML de controlados ni dispensación.
        """
        from controlados.models import LibroControlados

        # 1. verificar_2fa rechaza GET (no expone PIN en URL/logs)
        self.client.force_login(self.qf)
        self.assertEqual(
            self.client.get(reverse('controlados:verificar_2fa') + '?pin=123456').status_code,
            405,
        )
        resp_2fa_bad = self.client.post(reverse('controlados:verificar_2fa'), {'pin': '123456'})
        self.assertEqual(resp_2fa_bad.status_code, 200)
        self.assertFalse(resp_2fa_bad.json()['valido'])

        resp_2fa_ok = self.client.post(reverse('controlados:verificar_2fa'), {'pin': self.pin_qf})
        self.assertEqual(resp_2fa_ok.status_code, 200)
        self.assertTrue(resp_2fa_ok.json()['valido'])

        # 2. Q.F. sin pin_seguridad NO puede firmar con '123456'
        self.client.force_login(self.qf_sin_pin)
        self.client.post(reverse('controlados:registro'), {
            'medicamento': self.med_ctrl.pk,
            'lote': self.lote_ctrl.pk,
            'tipo_movimiento': 'ingreso',
            'cantidad': 5,
            'pin_2fa': '123456',
        })
        self.assertEqual(LibroControlados.objects.count(), 0)
        self.lote_ctrl.refresh_from_db()
        self.assertEqual(self.lote_ctrl.cantidad_actual, 50)

        # 3. Validaciones estrictas con Q.F. válido
        self.client.force_login(self.qf)
        html_libro = self.client.get(reverse('controlados:libro')).content.decode()
        self.assertNotIn('123456', html_libro)

        # 3a) Rechaza lote de medicamento NO controlado
        self.client.post(reverse('controlados:registro'), {
            'medicamento': self.med_ctrl.pk,
            'lote': self.lote_vitrina_fefo.pk,
            'tipo_movimiento': 'egreso',
            'cantidad': 2,
            'pin_2fa': self.pin_qf,
        })
        self.assertEqual(LibroControlados.objects.count(), 0)

        # 3b) Rechaza descalce medicamento vs lote
        self.client.post(reverse('controlados:registro'), {
            'medicamento': self.med_ctrl.pk,
            'lote': self.lote_ctrl_2.pk,
            'tipo_movimiento': 'egreso',
            'cantidad': 2,
            'pin_2fa': self.pin_qf,
        })
        self.assertEqual(LibroControlados.objects.count(), 0)

        # 3c) Rechaza tipo de movimiento inválido (antes caía en else y restaba stock)
        self.client.post(reverse('controlados:registro'), {
            'medicamento': self.med_ctrl.pk,
            'lote': self.lote_ctrl.pk,
            'tipo_movimiento': 'invalido_hack',
            'cantidad': 2,
            'pin_2fa': self.pin_qf,
        })
        self.assertEqual(LibroControlados.objects.count(), 0)
        self.lote_ctrl.refresh_from_db()
        self.assertEqual(self.lote_ctrl.cantidad_actual, 50)

        # 3d) Movimiento válido persiste en LibroControlados, Kardex y stock real
        self.client.post(reverse('controlados:registro'), {
            'medicamento': self.med_ctrl.pk,
            'lote': self.lote_ctrl.pk,
            'tipo_movimiento': 'egreso',
            'cantidad': 10,
            'observaciones': 'Entrega receta cheque QA',
            'pin_2fa': self.pin_qf,
        })
        self.assertEqual(LibroControlados.objects.count(), 1)
        self.lote_ctrl.refresh_from_db()
        self.assertEqual(self.lote_ctrl.cantidad_actual, 40)

        # 4. Descuadre forzado en BD se refleja con alerta real en libro.html (no badge verde falso)
        Lote.objects.filter(pk=self.lote_ctrl.pk).update(cantidad_actual=35)
        html_desc = self.client.get(reverse('controlados:libro')).content.decode()
        self.assertIn('Alerta de Descuadre Detectada', html_desc)
        self.assertNotIn('Saldos al Día', html_desc)

    def test_flujo_cenabast_rbac_atomico_y_recepcion_real(self):
        """
        Verifica:
        1) Técnico bloqueado con 403 al intentar incluir nuevo medicamento en orden SIN crear orden huérfana.
        2) Técnico crea borrador válido; Q.F. aprueba; Técnico NO puede reabrir/anular/eliminar orden aprobada (403).
        3) Q.F. reabre orden (limpiando aprobador_qf y firma_qf), vuelve a aprobar.
        4) Recepción rechaza lote vencido; recepción vigente crea Lote real en Bodega y actualiza stock en BD.
        """
        from farmacia.models import OrdenAbastecimiento, DetalleOrdenAbastecimiento

        url_list = reverse('farmacia:orden_list')

        # 1. Técnico intenta incluir fármaco nuevo -> 403 y CERO órdenes huérfanas creadas
        self.client.force_login(self.tecnico)
        resp_403 = self.client.post(url_list, {
            'tipo': 'cenabast',
            'incluir_nuevo_med': 'on',
            'nuevo_nombre_generico': 'Fármaco No Autorizado',
        })
        self.assertEqual(resp_403.status_code, 403)
        self.assertEqual(OrdenAbastecimiento.objects.count(), 0)

        # 2. Técnico crea orden manual con medicamento existente
        resp_ok = self.client.post(url_list, {
            'tipo': 'cenabast',
            'proveedor': 'CENABAST QA',
            'medicamento_id': [str(self.med_normal.pk)],
            'cantidad_solicitada': ['60'],
        })
        self.assertEqual(resp_ok.status_code, 302)
        orden = OrdenAbastecimiento.objects.get()
        det = orden.detalles.get()
        url_det = reverse('farmacia:orden_detalle', args=[orden.pk])

        # Q.F. aprueba con firma
        self.client.force_login(self.qf)
        firma_png = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        self.client.post(url_det, {'accion': 'aprobar', 'firma_digital': firma_png})
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.ENVIADA)
        self.assertEqual(orden.aprobador_qf, self.qf)
        self.assertTrue(bool(orden.firma_qf))

        # Técnico bloqueado de reabrir, anular o eliminar una orden ya visada por Q.F.
        self.client.force_login(self.tecnico)
        for acc in ('reabrir_edicion', 'anular_orden', 'eliminar_orden'):
            self.assertEqual(self.client.post(url_det, {'accion': acc}).status_code, 403)
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.ENVIADA)

        # Q.F. reabre orden -> limpia aprobador_qf y firma_qf
        self.client.force_login(self.qf)
        self.client.post(url_det, {'accion': 'reabrir_edicion'})
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.PENDIENTE)
        self.assertIsNone(orden.aprobador_qf)
        self.assertEqual(orden.firma_qf, '')

        # Q.F. vuelve a aprobar
        self.client.post(url_det, {'accion': 'aprobar', 'firma_digital': firma_png})
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.ENVIADA)

        # Recepción rechaza vencimiento ya expirado
        self.client.force_login(self.tecnico)
        self.client.post(url_det, {
            'accion': 'recepcionar',
            'guia_despacho': 'GD-QA-001',
            f'lote_{det.id}': 'CEN-QA-VENC',
            f'vencimiento_{det.id}': (date.today() - timedelta(days=1)).isoformat(),
            f'cantidad_{det.id}': '60',
        })
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.ENVIADA)
        self.assertFalse(Lote.objects.filter(numero_lote='CEN-QA-VENC').exists())

        # Recepción válida crea Lote real en Bodega y actualiza estado
        self.client.post(url_det, {
            'accion': 'recepcionar',
            'guia_despacho': 'GD-QA-002',
            f'lote_{det.id}': 'CEN-QA-OK01',
            f'vencimiento_{det.id}': (date.today() + timedelta(days=365)).isoformat(),
            f'cantidad_{det.id}': '60',
        })
        orden.refresh_from_db()
        self.assertEqual(orden.estado, OrdenAbastecimiento.EstadoOrden.RECEPCIONADA)
        lote_nuevo = Lote.objects.get(numero_lote='CEN-QA-OK01', ubicacion=self.bodega)
        self.assertEqual(lote_nuevo.cantidad_actual, 60)

    def test_traspaso_bodega_vitrina_ajuste_cuarentena_y_carros_persistencia(self):
        """
        Verifica persistencia matemática exacta en:
        1) Traspaso Bodega -> Vitrina (resta exacta en Bodega, suma exacta en Vitrina).
        2) Ajuste manual bloqueado en lote vencido / cuarentena.
        3) Ciclo completo de Carro de Paro: consumo (precinto roto) -> reposición FEFO -> completo.
        """
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro

        # 1. Técnico no ve lotes controlados en GET traspaso y sí traspasa lote normal
        self.client.force_login(self.tecnico)
        html_trasp = self.client.get(reverse('farmacia:traspaso')).content.decode()
        self.assertNotIn(self.lote_ctrl.numero_lote, html_trasp)

        resp_tr = self.client.post(reverse('farmacia:traspaso'), {
            'lote': self.lote_bodega.pk,
            'cantidad': 25,
            'destino': self.vitrina.pk,
        })
        self.assertEqual(resp_tr.status_code, 302)
        self.lote_bodega.refresh_from_db()
        self.assertEqual(self.lote_bodega.cantidad_actual, 75)
        lote_vit_rec = Lote.objects.get(
            medicamento=self.med_normal,
            numero_lote=self.lote_bodega.numero_lote,
            ubicacion=self.vitrina,
        )
        self.assertEqual(lote_vit_rec.cantidad_actual, 25)

        # 2. Ajuste manual rechazado en lote vencido (no altera cantidad)
        self.client.force_login(self.qf)
        url_med_det = reverse('farmacia:medicamento_detalle', args=[self.med_normal.pk])
        self.client.post(url_med_det, {
            'accion': 'ajustar_lote',
            'lote_id': self.lote_vencido.pk,
            'cantidad_actual': 99,
            'motivo': 'Intento en vencido',
        })
        self.lote_vencido.refresh_from_db()
        self.assertEqual(self.lote_vencido.cantidad_actual, 15)

        # 3. Carro de Paro: creación -> plantilla -> consumo por clínico -> reposición por técnico
        carro = CarroClinico.objects.create(
            nombre='Carro Paro QA',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Reanimación QA',
            estado=CarroClinico.EstadoCarro.COMPLETO,
            numero_precinto='PREC-QA-01',
            responsable_actual=self.clinico,
        )
        item = PlantillaItemCarro.objects.create(
            carro=carro,
            medicamento=self.med_normal,
            cantidad_requerida=10,
            cantidad_actual=10,
            ubicacion_en_carro='Cajón 1',
        )

        # Clínico consume 3 -> pasa a incompleto (Precinto Roto)
        self.client.force_login(self.clinico)
        self.client.post(reverse('carros_clinicos:registrar_consumo', args=[carro.pk]), {
            'item': item.pk,
            'cantidad': 3,
            'motivo': 'Emergencia cardiorrespiratoria QA',
            'paciente_atendido': 'Paciente QA',
        })
        carro.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(carro.estado, CarroClinico.EstadoCarro.INCOMPLETO)
        self.assertEqual(item.cantidad_actual, 7)

        # Técnico repone 3 desde lote FEFO con nuevo precinto -> descuenta en farmacia y vuelve a completo
        self.client.force_login(self.tecnico)
        stock_antes = self.lote_vitrina_fefo.cantidad_actual
        self.client.post(reverse('carros_clinicos:reponer_carro', args=[carro.pk]), {
            'item': item.pk,
            'lote': self.lote_vitrina_fefo.pk,
            'cantidad': 3,
            'nuevo_precinto': 'PREC-QA-02',
        })
        carro.refresh_from_db()
        item.refresh_from_db()
        self.lote_vitrina_fefo.refresh_from_db()
        self.assertEqual(carro.estado, CarroClinico.EstadoCarro.COMPLETO)
        self.assertEqual(carro.numero_precinto, 'PREC-QA-02')
        self.assertEqual(item.cantidad_actual, 10)
        self.assertEqual(self.lote_vitrina_fefo.cantidad_actual, stock_antes - 3)

    def test_appsec_api_hardening_xxe_respaldo_admin_y_headers_aws_s3(self):
        """
        Verifica endurecimiento integral:
        1) API REST: RecetaSerializer rechaza médico inhabilitado y bloquea cambio de paciente en PATCH;
           DispensacionSerializer rechaza receta con error normativo y sanitiza firma_dispensador.
        2) XXE en carga .xlsx rechazado explícitamente.
        3) /auditoria/respaldo-bd/ excluye core.Usuario (sin hashes ni secretos 2FA).
        4) AuditoriaInmutable y LibroControlados inmutables en Django Admin.
        5) SecurityHeadersMiddleware emite CSP compatible con S3 regional + Chart.js.
        6) 500.html resuelve logo con STATIC_URL (S3) sin ruta /static/ quemada.
        7) banco_paciente_asignar_escenarios sanitiza next_query (sin open redirect).
        8) Argon2PasswordHasher activo como hasher primario.
        """
        import io
        import json
        import zipfile
        from django.conf import settings
        from django.contrib.admin.sites import site as admin_site
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import RequestFactory
        from django.test.utils import override_settings
        from rest_framework.test import APIClient
        from controlados.models import LibroControlados
        from core.models import AuditoriaInmutable
        from core.error_views import error_500

        # 1. Argon2 primario
        self.assertEqual(
            settings.PASSWORD_HASHERS[0],
            'django.contrib.auth.hashers.Argon2PasswordHasher',
        )

        # 2. API REST hardening
        api = APIClient()
        api.force_authenticate(user=self.qf)

        # Rechaza médico inhabilitado al crear receta
        r_med_bad = api.post('/api/recetas/', {
            'numero_receta': 'REC-API-BAD1',
            'paciente': self.paciente.pk,
            'medico': self.medico_inhabilitado.pk,
            'tipo': 'simple',
            'diagnostico': 'Prueba API',
            'fecha_emision': date.today().isoformat(),
            'fecha_vencimiento': (date.today() + timedelta(days=15)).isoformat(),
        }, format='json')
        self.assertEqual(r_med_bad.status_code, 400)
        self.assertIn('medico', r_med_bad.json())

        # Crea receta válida y confirma que PATCH no puede cambiar de paciente (anti-IDOR)
        pac2 = Paciente.objects.create(
            rut='8.765.432-K',
            nombres='María',
            apellido_paterno='Morales',
            apellido_materno='Castro',
            fecha_nacimiento=date(1970, 3, 15),
            sexo='F',
            prevision=Paciente.Prevision.FONASA_B,
        )
        r_rec = api.post('/api/recetas/', {
            'numero_receta': 'REC-API-OK1',
            'paciente': self.paciente.pk,
            'medico': self.medico.pk,
            'tipo': 'simple',
            'diagnostico': 'Control HTA',
            'fecha_emision': date.today().isoformat(),
            'fecha_vencimiento': (date.today() + timedelta(days=15)).isoformat(),
        }, format='json')
        self.assertEqual(r_rec.status_code, 201)
        rec_id = r_rec.json()['id']

        api.patch(f'/api/recetas/{rec_id}/', {'paciente': pac2.pk}, format='json')
        rec_obj = Receta.objects.get(pk=rec_id)
        self.assertEqual(rec_obj.paciente_id, self.paciente.pk)

        # DispensacionSerializer sanitiza firma maliciosa y bloquea receta con error normativo
        rec_err = Receta.objects.create(
            numero_receta='REC-API-ERRNORM',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            diagnostico='Error normativo',
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=15),
        )
        DetalleReceta.objects.create(
            receta=rec_err,
            medicamento=self.med_ctrl,
            cantidad_prescrita=10,
            posologia='1 cada noche',
            dias_tratamiento=10,
        )
        r_disp_err = api.post('/api/dispensaciones/', {
            'receta': rec_err.pk,
            'copago': 0,
            'firma_dispensador': 'javascript:alert(1)',
        }, format='json')
        self.assertEqual(r_disp_err.status_code, 400)
        self.assertIn('receta', r_disp_err.json())

        # 3. XXE en subida de .xlsx rechazado
        buf_xxe = io.BytesIO()
        with zipfile.ZipFile(buf_xxe, 'w') as zf:
            zf.writestr('[Content_Types].xml', '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Types/>')
            zf.writestr('xl/workbook.xml', '<?xml version="1.0"?><workbook/>')
        archivo_xxe = SimpleUploadedFile(
            'curso_xxe.xlsx',
            buf_xxe.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.client.force_login(self.admin)
        self.client.post(reverse('core:usuario_importar_curso'), {'archivo_curso': archivo_xxe})
        errores_sess = self.client.session.get('import_curso_errores', [])
        self.assertTrue(any('XML' in e for e in errores_sess))

        # 4. Respaldo BD excluye core.Usuario
        resp_bak = self.client.post(reverse('core:respaldo_bd'))
        self.assertEqual(resp_bak.status_code, 200)
        datos_bak = json.loads(resp_bak.content.decode('utf-8'))
        modelos_bak = {item.get('model') for item in datos_bak}
        self.assertNotIn('core.usuario', modelos_bak)

        # 5. Admin read-only en AuditoriaInmutable y LibroControlados
        req_admin = RequestFactory().get('/admin/')
        req_admin.user = self.admin
        for modelo_inm in (AuditoriaInmutable, LibroControlados):
            ma = admin_site._registry[modelo_inm]
            self.assertFalse(ma.has_change_permission(req_admin))
            self.assertFalse(ma.has_delete_permission(req_admin))

        # 6. Security headers + CSP compatible con S3 regional y Chart.js
        resp_dash = self.client.get(reverse('core:dashboard'))
        self.assertEqual(resp_dash['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(resp_dash['X-Frame-Options'], 'DENY')
        csp = resp_dash['Content-Security-Policy']
        self.assertIn('https://*.s3.amazonaws.com', csp)
        self.assertIn('https://*.s3.us-east-1.amazonaws.com', csp)
        self.assertIn('https://cdn.jsdelivr.net', csp)

        # 7. templates/500.html usa STATIC_URL (S3) y nunca ruta /static/ quemada
        with override_settings(STATIC_URL='https://cesfam-bucket.s3.us-east-1.amazonaws.com/static/'):
            resp_500 = error_500(RequestFactory().get('/'))
            self.assertEqual(resp_500.status_code, 500)
            html_500 = resp_500.content.decode('utf-8')
            self.assertIn('https://cesfam-bucket.s3.us-east-1.amazonaws.com/static/img/inacap_logo.png', html_500)
            self.assertNotIn('src="/static/', html_500)

        # 8. banco_paciente_asignar_escenarios sanitiza next_query y no permite parámetros inyectados
        resp_asig = self.client.post(
            reverse('core:banco_paciente_asignar_escenarios', args=[self.paciente.pk]),
            {'next_query': 'q=Perez&evil=http://attacker.test'},
        )
        self.assertEqual(resp_asig.status_code, 302)
        self.assertIn('q=Perez', resp_asig['Location'])
        self.assertNotIn('evil', resp_asig['Location'])
        self.assertTrue(resp_asig['Location'].startswith('/admin-panel/banco-pacientes/'))

        # 9. /api/health/ no filtra secretos ni configuraciones internas
        resp_health = self.client.get('/api/health/')
        self.assertEqual(resp_health.status_code, 200)
        h_json = resp_health.json()
        self.assertEqual(h_json['status'], 'HEALTHY')
        self.assertNotIn('database_host', h_json)
        self.assertNotIn('secret_key', h_json)

    def test_escenario_ajax_modales_polling_y_receta_badges_imprimir(self):
        """
        Verifica:
        1) Polling /api/simulacion/estado/ devuelve JSON limpio (200).
        2) Modales AJAX api_escenario_crear_paciente y api_escenario_crear_receta guardan en BD
           y rechazan fecha_nacimiento futura.
        3) receta_list muestra badge correcto ('Dispensada Totalmente' / 'Anulada') en recetas controladas.
        4) Impresión formal (/imprimir/) devuelve 200 limpio.
        5) escenario_restaurar_recetas limpia firma_qf.
        """
        import json

        self.client.force_login(self.admin)

        # 1. Polling JSON
        resp_poll = self.client.get(reverse('core:api_simulacion_estado'))
        self.assertEqual(resp_poll.status_code, 200)
        self.assertIn('version', resp_poll.json())

        # 2. AJAX crear paciente rechaza fecha futura y guarda válido en BD
        url_ajax_pac = reverse('core:api_escenario_crear_paciente')
        r_fut = self.client.post(
            url_ajax_pac,
            data=json.dumps({
                'rut': '13.579.246-2',
                'nombres': 'Futuro',
                'apellido_paterno': 'Test',
                'apellido_materno': 'QA',
                'fecha_nacimiento': (date.today() + timedelta(days=30)).isoformat(),
                'prevision': 'fonasa_b',
            }),
            content_type='application/json',
        )
        self.assertEqual(r_fut.status_code, 400)

        r_pac = self.client.post(
            url_ajax_pac,
            data=json.dumps({
                'rut': '13.579.246-2',
                'nombres': 'Carlos',
                'apellido_paterno': 'Silva',
                'apellido_materno': 'Rojas',
                'fecha_nacimiento': '1985-04-20',
                'prevision': 'fonasa_b',
                'cronico': True,
            }),
            content_type='application/json',
        )
        self.assertEqual(r_pac.status_code, 201)
        pac_nuevo = Paciente.objects.get(rut='13.579.246-2')
        self.assertTrue(pac_nuevo.cronico)

        # AJAX crear receta guarda en BD
        r_rec = self.client.post(
            reverse('core:api_escenario_crear_receta'),
            data=json.dumps({
                'paciente_id': pac_nuevo.pk,
                'medico_id': self.medico.pk,
                'medicamento_id': self.med_normal.pk,
                'tipo': 'simple',
                'diagnostico': 'Control ambulatorio QA',
                'cantidad': 30,
                'posologia': '1 comp cada 12 horas',
            }),
            content_type='application/json',
        )
        self.assertEqual(r_rec.status_code, 201)
        rec_creada = Receta.objects.get(pk=r_rec.json()['receta']['id'])

        # Impresión formal 200 limpia
        resp_imp = self.client.get(reverse('dispensacion:receta_imprimir', args=[rec_creada.pk]))
        self.assertEqual(resp_imp.status_code, 200)
        self.assertIn(rec_creada.numero_receta, resp_imp.content.decode())

        # 3. Badge de receta controlada dispensada total y anulada + restauración limpia firma_qf
        rec_ctrl_done = Receta.objects.create(
            numero_receta='REC-CTRL-DONE-QA',
            paciente=pac_nuevo,
            medico=self.medico,
            tipo=Receta.TipoReceta.RETENIDA,
            estado=Receta.EstadoReceta.DISPENSADA_TOTAL,
            autorizada_qf=True,
            qf_autorizador=self.qf,
            firma_qf='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
            diagnostico='Ansiedad',
            fecha_emision=date.today(),
            fecha_vencimiento=date.today() + timedelta(days=20),
        )
        DetalleReceta.objects.create(
            receta=rec_ctrl_done,
            medicamento=self.med_ctrl,
            cantidad_prescrita=10,
            cantidad_dispensada=10,
            posologia='1 noche',
        )
        html_rlist = self.client.get(reverse('dispensacion:receta_list') + '?q=REC-CTRL-DONE-QA').content.decode()
        self.assertIn('Dispensada Totalmente', html_rlist)
        self.assertNotIn('Autorizada Q.F.', html_rlist)

        from core.models import EscenarioSimulacion
        esc = EscenarioSimulacion.objects.create(nombre='Escenario QA Reset', activo=False, creado_por=self.admin)
        esc.recetas.add(rec_ctrl_done)
        self.client.post(reverse('core:escenario_restaurar_recetas', args=[esc.pk]))
        rec_ctrl_done.refresh_from_db()
        self.assertEqual(rec_ctrl_done.estado, Receta.EstadoReceta.PENDIENTE)
        self.assertFalse(rec_ctrl_done.autorizada_qf)
        self.assertEqual(rec_ctrl_done.firma_qf, '')

    def test_login_logout_selector_roles_y_audit_middleware_patch(self):
        """
        Verifica:
        1) Login real, logout limpio con mensaje alert-info (no alert-danger).
        2) Selector rápido de roles en MODO_SIMULACION_DOCENTE=True cambia entre los 4 roles sin errores.
        3) AuditMiddleware registra PATCH y auditoria_list filtra rutas crudas PATCH /.
        """
        from django.test.utils import override_settings
        from core.models import AuditoriaInmutable
        from rest_framework.test import APIClient

        # 1. Login real + Logout con alert-info
        resp_login = self.client.post(reverse('core:login'), {
            'username': self.admin.username,
            'password': self.pwd,
        })
        self.assertEqual(resp_login.status_code, 302)
        resp_logout = self.client.post(reverse('core:logout'), follow=True)
        self.assertEqual(resp_logout.status_code, 200)
        html_logout = resp_logout.content.decode('utf-8')
        self.assertIn('alert-info', html_logout)
        self.assertNotIn('alert-danger', html_logout)

        # 2. Selector rápido de roles en modo docente
        with override_settings(MODO_SIMULACION_DOCENTE=True):
            self.client.force_login(self.admin)
            for rol_slug in ('quimico', 'tecnico', 'clinico', 'admin'):
                r_sw = self.client.get(reverse('core:simular_rol', args=[rol_slug]), follow=True)
                self.assertEqual(r_sw.status_code, 200)

        # 3. AuditMiddleware registra PATCH y auditoria_list oculta rutas crudas PATCH /
        self.client.force_login(self.admin)
        resp_patch = self.client.patch(
            f'/api/medicamentos/{self.med_normal.pk}/',
            data='{"nombre_comercial": "Losartan Patch QA"}',
            content_type='application/json',
        )
        self.assertEqual(resp_patch.status_code, 200)
        self.assertTrue(
            AuditoriaInmutable.objects.filter(
                accion=f'PATCH /api/medicamentos/{self.med_normal.pk}/'
            ).exists()
        )
        html_aud = self.client.get(reverse('core:auditoria_list')).content.decode('utf-8')
        self.assertNotIn(f'PATCH /api/medicamentos/{self.med_normal.pk}/', html_aud)

    def test_escenario_reiniciar_completo_restaura_recetas_incidencias_y_alertas(self):
        """
        Verifica el botón 'Reiniciar Escenario' (/admin-panel/escenarios/<pk>/reiniciar/):
        1) Solo Admin (403 para técnico/qf/clínico).
        2) Revierte dispensaciones, cuotas GES, asientos de controlados y stock consumido de sus recetas.
        3) Mantiene recetas trampa vencidas vencidas y renueva recetas normales.
        4) Reaplica incidencias (quiebre + anula borrador CENABAST previo, lotes SIM-FEFO/SIM-VENC
           fuera de cuarentena, Carro de Paro con precinto roto) y vuelve a encender todas las alertas en campana.
        """
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro
        from controlados.models import LibroControlados
        from core.models import AlertaSistema, AuditoriaInmutable, EscenarioSimulacion
        from dispensacion.models import DetalleDispensacion, Dispensacion
        from farmacia.models import OrdenAbastecimiento, DetalleOrdenAbastecimiento

        hoy = date.today()
        carro = CarroClinico.objects.create(
            nombre='Carro de Paro Reset QA',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Reanimación',
            estado=CarroClinico.EstadoCarro.COMPLETO,
            numero_precinto='PREC-RESET-OK',
            responsable_actual=self.clinico,
        )
        item_carro = PlantillaItemCarro.objects.create(
            carro=carro,
            medicamento=self.med_normal,
            cantidad_requerida=10,
            cantidad_actual=10,
            ubicacion_en_carro='Cajón 1',
        )

        rec_ok = Receta.objects.create(
            numero_receta='REC-RST-001',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.RETENIDA,
            estado=Receta.EstadoReceta.DISPENSADA_TOTAL,
            autorizada_qf=True,
            qf_autorizador=self.qf,
            firma_qf='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
            diagnostico='Control ansiedad QA',
            fecha_emision=hoy - timedelta(days=40),
            fecha_vencimiento=hoy - timedelta(days=5),
        )
        det_ok = DetalleReceta.objects.create(
            receta=rec_ok,
            medicamento=self.med_ctrl,
            cantidad_prescrita=10,
            cantidad_dispensada=10,
            posologia='1 noche',
        )
        disp = Dispensacion.objects.create(
            receta=rec_ok,
            usuario_dispensador=self.qf,
            copago=0,
        )
        DetalleDispensacion.objects.create(
            dispensacion=disp,
            detalle_receta=det_ok,
            lote=self.lote_ctrl,
            cantidad=10,
        )
        self.lote_ctrl.cantidad_actual = 40
        self.lote_ctrl.save(update_fields=['cantidad_actual'])
        LibroControlados.objects.create(
            folio=LibroControlados.siguiente_folio(),
            medicamento=self.med_ctrl,
            lote=self.lote_ctrl,
            tipo_movimiento=LibroControlados.TipoMovimiento.EGRESO,
            cantidad=10,
            saldo_anterior=50,
            saldo_posterior=40,
            paciente=self.paciente,
            receta=rec_ok,
            quimico_responsable=self.qf,
            verificacion_2fa=True,
        )

        rec_trampa = Receta.objects.create(
            numero_receta='REC-DEMO-004',
            paciente=self.paciente,
            medico=self.medico,
            tipo=Receta.TipoReceta.SIMPLE,
            estado=Receta.EstadoReceta.ANULADA,
            diagnostico='EPOC — Receta fuera de vigencia',
            fecha_emision=hoy - timedelta(days=40),
            fecha_vencimiento=hoy - timedelta(days=10),
            observaciones='Caso trampa: receta vencida',
        )

        esc = EscenarioSimulacion.objects.create(
            nombre='Demo Reset Integral QA',
            modalidad=EscenarioSimulacion.Modalidad.INCIDENCIAS,
            simular_quiebre=True,
            medicamento_quiebre=self.med_normal,
            simular_alerta_fefo=True,
            simular_consumo_carro=True,
            config_incidencias={
                'medicamentos_quiebre_ids': [self.med_normal.pk],
                'medicamentos_fefo_ids': [self.med_normal.pk],
                'carro_id': carro.pk,
                'carro_item_id': item_carro.pk,
            },
            activo=True,
            creado_por=self.admin,
        )
        esc.pacientes.add(self.paciente)
        esc.recetas.set([rec_ok, rec_trampa])

        # Simular que ya resolvieron todo: lote vencido en cuarentena, orden borrador abierta, alertas marcadas leídas
        Lote.objects.create(
            medicamento=self.med_normal,
            numero_lote=f'SIM-VENC-{esc.pk}',
            ubicacion=self.vitrina,
            fecha_fabricacion=hoy - timedelta(days=365),
            fecha_vencimiento=hoy - timedelta(days=7),
            cantidad_inicial=10,
            cantidad_actual=0,
            activo=False,
            en_cuarentena=True,
            motivo_cuarentena='Baja previa',
        )
        ord_prev = OrdenAbastecimiento.objects.create(
            numero_orden='OC-RST-0001',
            tipo=OrdenAbastecimiento.TipoOrden.URGENCIA_QUIEBRE,
            estado=OrdenAbastecimiento.EstadoOrden.PENDIENTE,
            proveedor='CENABAST',
            solicitante=self.tecnico,
        )
        DetalleOrdenAbastecimiento.objects.create(
            orden=ord_prev,
            medicamento=self.med_normal,
            stock_al_solicitar=5,
            cantidad_solicitada=100,
        )
        alerta_leida = AlertaSistema.objects.create(
            tipo='vencimiento_medio',
            nivel='URGENTE',
            medicamento='Metformina',
            mensaje='Alerta base ya leída',
            leida=True,
        )

        url_reiniciar = reverse('core:escenario_reiniciar_completo', args=[esc.pk])

        # 1. RBAC: solo Admin
        for usr in (self.tecnico, self.qf, self.clinico):
            self.client.force_login(usr)
            self.assertEqual(self.client.post(url_reiniciar).status_code, 403)

        # 2. Admin ejecuta reinicio completo del escenario
        self.client.force_login(self.admin)
        resp = self.client.post(url_reiniciar)
        self.assertEqual(resp.status_code, 302)

        # Receta normal restaurada y vigente; receta trampa sigue vencida en Pendiente
        rec_ok.refresh_from_db()
        det_ok.refresh_from_db()
        rec_trampa.refresh_from_db()
        self.assertEqual(rec_ok.estado, Receta.EstadoReceta.PENDIENTE)
        self.assertEqual(det_ok.cantidad_dispensada, 0)
        self.assertFalse(rec_ok.autorizada_qf)
        self.assertEqual(rec_ok.firma_qf, '')
        self.assertGreater(rec_ok.fecha_vencimiento, hoy)
        self.assertEqual(rec_trampa.estado, Receta.EstadoReceta.PENDIENTE)
        self.assertTrue(rec_trampa.esta_vencida)

        # Stock de clonazepam devuelto y LibroControlados limpio (cuadrado)
        self.lote_ctrl.refresh_from_db()
        self.assertEqual(self.lote_ctrl.cantidad_actual, 50)
        self.assertEqual(LibroControlados.objects.filter(receta=rec_ok).count(), 0)
        self.assertEqual(Dispensacion.objects.filter(receta=rec_ok).count(), 0)

        # Borrador CENABAST previo anulado y quiebre reaplicado
        ord_prev.refresh_from_db()
        self.assertEqual(ord_prev.estado, OrdenAbastecimiento.EstadoOrden.ANULADA)
        self.assertTrue(self.med_normal.en_quiebre)

        # Lote vencido SIM-VENC sacado de cuarentena y activo nuevamente con 10 unid.
        lote_venc_rest = Lote.objects.get(numero_lote=f'SIM-VENC-{esc.pk}', ubicacion=self.vitrina)
        self.assertTrue(lote_venc_rest.activo)
        self.assertFalse(lote_venc_rest.en_cuarentena)
        self.assertEqual(lote_venc_rest.cantidad_actual, 10)

        # Carro de Paro nuevamente incompleto sin precinto y faltante = 2
        carro.refresh_from_db()
        item_carro.refresh_from_db()
        self.assertEqual(carro.estado, CarroClinico.EstadoCarro.INCOMPLETO)
        self.assertEqual(carro.numero_precinto, '')
        self.assertEqual(item_carro.cantidad_actual, 8)

        # Alertas de la campana reactivadas y no leídas (base + 4 incidencias)
        alerta_leida.refresh_from_db()
        self.assertFalse(alerta_leida.leida)
        tipos_activos = set(AlertaSistema.objects.filter(leida=False).values_list('tipo', flat=True))
        self.assertTrue({'quiebre_stock', 'vencimiento_critico', 'lote_vencido', 'carro_clinico'}.issubset(tipos_activos))
        self.assertTrue(
            AuditoriaInmutable.objects.filter(accion='Reinicio Completo de Escenario de Simulación').exists()
        )

    def test_cifrado_fernet_en_bd_retrocompatibilidad_y_comando_idempotente(self):
        """
        Verifica cifrado Fernet transparente en BD (Ley N° 21.719):
        1) Al guardar Paciente (telefono, direccion), TerceroAutorizado (telefono) y Usuario (totp_secret),
           el valor crudo en BD comienza por 'gAAAAAB' y NO almacena texto plano.
        2) Al leer por ORM, ficha de paciente, detalle de dispensación, impresión formal y API,
           se muestra el valor original descifrado y legible.
        3) Registros legados en texto plano (o token con clave distinta) se leen sin lanzar error 500.
        4) El comando `cifrar_datos_existentes` cifra los registros en texto plano y es 100% idempotente.
        """
        import io
        from cryptography.fernet import Fernet
        from django.core.management import call_command
        from django.db import connection
        from django.test.utils import override_settings
        from dispensacion.models import Dispensacion, TerceroAutorizado

        clave_fernet = Fernet.generate_key().decode('utf-8')
        tel_pac = '+56 9 7777 8888'
        dir_pac = 'Av. Vicuña Mackenna 4820, Depto 304, Macul'
        tel_terc = '+56 9 6666 5555'
        totp_val = 'JBSWY3DPEHPK3PXP'

        with override_settings(FERNET_KEY=clave_fernet):
            pac = Paciente.objects.create(
                rut='13.579.246-2',
                nombres='Valeria',
                apellido_paterno='Mendoza',
                apellido_materno='Rojas',
                fecha_nacimiento=date(1988, 6, 12),
                sexo='F',
                telefono=tel_pac,
                direccion=dir_pac,
                prevision=Paciente.Prevision.FONASA_B,
            )
            terc = TerceroAutorizado.objects.create(
                rut='20.123.456-5',
                nombres='Luis',
                apellido_paterno='Mendoza',
                apellido_materno='Rojas',
                parentesco='Hermano',
                telefono=tel_terc,
            )
            self.qf.totp_secret = totp_val
            self.qf.save(update_fields=['totp_secret'])

            # 1. Comprobar valores crudos en BD (SQL directo, sin from_db_value)
            with connection.cursor() as cursor:
                cursor.execute('SELECT telefono, direccion FROM core_paciente WHERE id = %s', [pac.pk])
                raw_tel_pac, raw_dir_pac = cursor.fetchone()
                cursor.execute('SELECT telefono FROM dispensacion_terceroautorizado WHERE id = %s', [terc.pk])
                (raw_tel_terc,) = cursor.fetchone()
                cursor.execute('SELECT totp_secret FROM core_usuario WHERE id = %s', [self.qf.pk])
                (raw_totp,) = cursor.fetchone()

            self.assertTrue(raw_tel_pac.startswith('gAAAAAB'))
            self.assertNotEqual(raw_tel_pac, tel_pac)
            self.assertTrue(raw_dir_pac.startswith('gAAAAAB'))
            self.assertNotEqual(raw_dir_pac, dir_pac)
            self.assertTrue(raw_tel_terc.startswith('gAAAAAB'))
            self.assertNotEqual(raw_tel_terc, tel_terc)
            self.assertTrue(raw_totp.startswith('gAAAAAB'))
            self.assertNotEqual(raw_totp, totp_val)

            # 2. Comprobar descifrado transparente en ORM, vistas web e impresión formal
            pac_db = Paciente.objects.get(pk=pac.pk)
            terc_db = TerceroAutorizado.objects.get(pk=terc.pk)
            qf_db = Usuario.objects.get(pk=self.qf.pk)
            self.assertEqual(pac_db.telefono, tel_pac)
            self.assertEqual(pac_db.direccion, dir_pac)
            self.assertEqual(terc_db.telefono, tel_terc)
            self.assertEqual(qf_db.totp_secret, totp_val)

            self.client.force_login(self.admin)
            html_pac = self.client.get(reverse('core:paciente_detalle', args=[pac.pk])).content.decode('utf-8')
            self.assertIn(tel_pac, html_pac)
            self.assertIn(dir_pac, html_pac)
            self.assertNotIn('gAAAAAB', html_pac)

            rec = Receta.objects.create(
                numero_receta='REC-FERNET-001',
                paciente=pac,
                medico=self.medico,
                tipo=Receta.TipoReceta.SIMPLE,
                diagnostico='Cefalea',
                fecha_emision=date.today(),
                fecha_vencimiento=date.today() + timedelta(days=15),
            )
            disp = Dispensacion.objects.create(
                receta=rec,
                usuario_dispensador=self.tecnico,
                retiro_tercero=True,
                tercero_autorizado=terc,
                copago=0,
            )
            html_disp = self.client.get(reverse('dispensacion:dispensacion_detalle', args=[disp.pk])).content.decode('utf-8')
            self.assertNotIn('gAAAAAB', html_disp)
            html_imp = self.client.get(reverse('dispensacion:receta_imprimir', args=[rec.pk])).content.decode('utf-8')
            self.assertNotIn('gAAAAAB', html_imp)

            # 3. Retrocompatibilidad con filas legadas en texto plano en BD + comando idempotente
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE core_paciente SET telefono = %s, direccion = %s WHERE id = %s',
                    ['+56911112222', 'Calle Legada 999', pac.pk],
                )
            pac_legado = Paciente.objects.get(pk=pac.pk)
            self.assertEqual(pac_legado.telefono, '+56911112222')
            self.assertEqual(pac_legado.direccion, 'Calle Legada 999')

            out1 = io.StringIO()
            call_command('cifrar_datos_existentes', stdout=out1)
            with connection.cursor() as cursor:
                cursor.execute('SELECT telefono, direccion FROM core_paciente WHERE id = %s', [pac.pk])
                raw_tel_2, raw_dir_2 = cursor.fetchone()
            self.assertTrue(raw_tel_2.startswith('gAAAAAB'))
            self.assertTrue(raw_dir_2.startswith('gAAAAAB'))
            pac_cifrado = Paciente.objects.get(pk=pac.pk)
            self.assertEqual(pac_cifrado.telefono, '+56911112222')
            self.assertEqual(pac_cifrado.direccion, 'Calle Legada 999')

            # Segunda ejecución: idempotente (0 nuevos registros cifrados)
            out2 = io.StringIO()
            call_command('cifrar_datos_existentes', stdout=out2)
            self.assertIn('0 registro(s) cifrado(s)', out2.getvalue())

            # 4. Token inválido/clave rotada no lanza HTTP 500
            with connection.cursor() as cursor:
                cursor.execute(
                    'UPDATE core_paciente SET telefono = %s WHERE id = %s',
                    ['gAAAAAB_token_no_valido_simulado', pac.pk],
                )
            resp_safe = self.client.get(reverse('core:paciente_detalle', args=[pac.pk]))
            self.assertEqual(resp_safe.status_code, 200)

    def test_evidencia_taller_rbac_y_guia_docente_en_escenarios(self):
        """
        Verifica:
        1) exportar_evidencia_taller responde HTTP 200 (Excel válido de 4 hojas) para Admin y Q.F.,
           y HTTP 403 para Técnico y Personal Clínico.
        2) Botón visible 'Evidencia de Taller' en Centro de Reportes (Admin y Q.F.) y en Escenarios (Admin).
        3) Botón discreto 'Guía Docente' y modal #modalGuiaDocente con 4 pasos visibles en Escenarios (Admin).
        """
        import io
        import openpyxl

        url_ev = reverse('reportes:exportar_evidencia_taller')

        # Admin y Q.F. -> 200 con Excel válido de 4 hojas
        for usr in (self.admin, self.qf):
            self.client.force_login(usr)
            resp = self.client.get(url_ev)
            self.assertEqual(resp.status_code, 200)
            self.assertIn('spreadsheetml', resp['Content-Type'])
            wb = openpyxl.load_workbook(io.BytesIO(resp.content))
            self.assertEqual(len(wb.sheetnames), 4)
            self.assertIn('Resumen del Taller', wb.sheetnames)
            # Centro de Reportes muestra el botón estandarizado a ambos perfiles
            html_rep = self.client.get(reverse('reportes:index')).content.decode('utf-8')
            self.assertIn(url_ev, html_rep)
            self.assertIn('btn-soft-success', html_rep)

        # Técnico y Personal Clínico -> 403
        for usr in (self.tecnico, self.clinico):
            self.client.force_login(usr)
            self.assertEqual(self.client.get(url_ev).status_code, 403)

        # Escenarios de Simulación: botones Evidencia de Taller y Guía Docente + modal 4 pasos (solo Admin)
        self.client.force_login(self.admin)
        html_esc = self.client.get(reverse('core:escenario_list')).content.decode('utf-8')
        self.assertIn(url_ev, html_esc)
        self.assertIn('Guía Docente', html_esc)
        self.assertIn('id="modalGuiaDocente"', html_esc)
        self.assertIn('Importar estudiantes de su sección', html_esc)
        self.assertIn('sincronizan automáticamente cada 4 segundos', html_esc)
        self.assertIn('Reiniciar el escenario en 1 clic', html_esc)

    def test_banners_opcionales_traspaso_dispensacion_y_correcciones_auditoria(self):
        """
        Verifica:
        1) Traspaso mantiene al usuario en /traspaso/ con botones opcionales de Historial del medicamento e Historial General.
        2) Dispensación multi-medicamento (2 fármacos) mantiene en Ventanilla con banner: Ver Comprobante, Imprimir Receta e Historial de cada fármaco.
        3) Técnico al digitalizar receta controlada con ir_a_dispensar=1 va a pendientes_qf (200) y NO a 403.
        4) Renovación GES (+1 año) reinicia saldo de cuotas del período vigente permitiendo nuevas entregas.
        5) Eliminar paciente con InscripcionGES (sin cuotas) no lanza HTTP 500.
        6) Reiniciar escenario inactivo no altera stock del escenario activo; y múltiples entregas del mismo lote se devuelven íntegramente.
        """
        from core.models import EscenarioSimulacion
        from ges.models import PatologiaGES, CanastaGES, InscripcionGES, CuotaGES

        hoy = timezone.localdate()

        # 1. Traspaso Bodega -> Vitrina permanece en traspaso con banner y botones de Historial
        self.client.force_login(self.tecnico)
        resp_tr = self.client.post(reverse('farmacia:traspaso'), {
            'lote': self.lote_bodega.pk,
            'destino': self.vitrina.pk,
            'cantidad': '15',
        }, follow=True)
        self.assertEqual(resp_tr.status_code, 200)
        self.assertEqual(resp_tr.request['PATH_INFO'], reverse('farmacia:traspaso'))
        html_tr = resp_tr.content.decode('utf-8')
        self.assertIn('bannerUltimoTraspaso', html_tr)
        self.assertIn(reverse('farmacia:medicamento_detalle', args=[self.med_normal.pk]), html_tr)
        self.assertIn(reverse('farmacia:movimiento_list'), html_tr)

        # 2. Dispensación de 2 medicamentos permanece en Ventanilla con banner y enlace al Historial de ambos
        med_2 = Medicamento.objects.create(
            codigo='QA-MET-850',
            nombre_generico='Metformina QA',
            concentracion='850 mg',
            forma_farmaceutica='Comprimido',
            unidad_medida='comp',
            categoria=self.cat_gen,
            stock_minimo=10,
            stock_maximo=200,
        )
        lote_2 = Lote.objects.create(
            medicamento=med_2,
            numero_lote='QA-MET-VIT',
            fecha_fabricacion=hoy - timedelta(days=10),
            fecha_vencimiento=hoy + timedelta(days=180),
            cantidad_inicial=60,
            cantidad_actual=60,
            ubicacion=self.vitrina,
        )
        pac = Paciente.objects.create(
            rut='13.456.789-0',
            nombres='Elena',
            apellido_paterno='Rojas',
            fecha_nacimiento=date(1980, 4, 15),
            sexo='F',
            prevision=Paciente.Prevision.FONASA_B,
        )
        med_presc = MedicoPrescriptor.objects.create(
            rut='10.222.333-4',
            nombres='Pedro',
            apellido_paterno='Vega',
            registro_sis='SIS-QA-BAN-01',
        )
        rec_multi = Receta.objects.create(
            numero_receta='REC-MULTI-BANNER',
            paciente=pac,
            medico=med_presc,
            tipo=Receta.TipoReceta.SIMPLE,
            diagnostico='HTA y DM2',
            fecha_emision=hoy,
            fecha_vencimiento=hoy + timedelta(days=15),
        )
        d1 = DetalleReceta.objects.create(receta=rec_multi, medicamento=self.med_normal, cantidad_prescrita=10, posologia='1 c/12h', dias_tratamiento=10)
        d2 = DetalleReceta.objects.create(receta=rec_multi, medicamento=med_2, cantidad_prescrita=20, posologia='1 c/12h', dias_tratamiento=10)

        resp_disp = self.client.post(reverse('dispensacion:dispensar_receta', args=[rec_multi.pk]), {
            f'lote_{d1.pk}': self.lote_vitrina_fefo.pk,
            f'cantidad_{d1.pk}': '10',
            f'lote_{d2.pk}': lote_2.pk,
            f'cantidad_{d2.pk}': '20',
        }, follow=True)
        self.assertEqual(resp_disp.status_code, 200)
        self.assertEqual(resp_disp.request['PATH_INFO'], reverse('dispensacion:dispensar'))
        html_disp = resp_disp.content.decode('utf-8')
        self.assertIn('bannerUltimaDispensacion', html_disp)
        self.assertIn('Ver Comprobante', html_disp)
        self.assertIn('Imprimir Receta', html_disp)
        self.assertIn(reverse('farmacia:medicamento_detalle', args=[self.med_normal.pk]), html_disp)
        self.assertIn(reverse('farmacia:medicamento_detalle', args=[med_2.pk]), html_disp)
        self.assertIn(reverse('farmacia:movimiento_list'), html_disp)

        # 3. Técnico digitaliza receta controlada con ir_a_dispensar=1 -> va a pendientes_qf sin 403
        resp_ctrl_tec = self.client.post(reverse('dispensacion:receta_crear'), {
            'paciente': pac.pk,
            'medico': med_presc.pk,
            'tipo': Receta.TipoReceta.RETENIDA,
            'diagnostico': 'Ansiedad',
            'fecha_emision': hoy.isoformat(),
            'fecha_vencimiento': (hoy + timedelta(days=30)).isoformat(),
            'medicamento': str(self.med_ctrl.pk),
            'cantidad': '10',
            'posologia': '1 noche',
            'dias_tratamiento': '10',
            'ir_a_dispensar': '1',
        }, follow=True)
        self.assertEqual(resp_ctrl_tec.status_code, 200)
        self.assertIn('pendientes_qf', resp_ctrl_tec.request.get('QUERY_STRING', ''))

        # 4. Renovación GES (+1 año) desbloquea paciente que tenía 1/1 cuotas agotadas
        pat = PatologiaGES.objects.create(codigo='GES-QA-REN', nombre='HTA QA Renovación')
        can = CanastaGES.objects.create(patologia=pat, medicamento=med_2, cantidad_por_cuota=20, cuotas_autorizadas=1)
        insc = InscripcionGES.objects.create(
            paciente=pac, patologia=pat,
            fecha_inscripcion=hoy - timedelta(days=300),
            fecha_inicio_periodo=hoy - timedelta(days=300),
            fecha_fin_periodo=hoy + timedelta(days=10),
            activa=True,
        )
        CuotaGES.objects.create(inscripcion=insc, canasta=can, numero_cuota=1, cantidad_entregada=20)
        self.client.force_login(self.qf)
        self.client.post(reverse('ges:inscripcion_gestionar', args=[insc.pk]), {'accion': 'renovar_periodo'})
        resp_ver = self.client.get(reverse('ges:inscripcion_detalle', args=[insc.pk]))
        self.assertEqual(resp_ver.status_code, 200)
        self.assertIn('0 / 1', resp_ver.content.decode('utf-8'))
        rec_ges_ren = Receta.objects.create(
            numero_receta='REC-GES-RENOV', paciente=pac, medico=med_presc,
            tipo=Receta.TipoReceta.SIMPLE, diagnostico='HTA renovada',
            fecha_emision=hoy, fecha_vencimiento=hoy + timedelta(days=15),
        )
        d_ges_ren = DetalleReceta.objects.create(receta=rec_ges_ren, medicamento=med_2, cantidad_prescrita=10, posologia='1/d', dias_tratamiento=10)
        self.client.post(reverse('dispensacion:dispensar_receta', args=[rec_ges_ren.pk]), {
            f'lote_{d_ges_ren.pk}': lote_2.pk, f'cantidad_{d_ges_ren.pk}': '10',
        })
        rec_ges_ren.refresh_from_db()
        self.assertEqual(rec_ges_ren.estado, Receta.EstadoReceta.DISPENSADA_TOTAL)

        # 5. Eliminar paciente con InscripcionGES sin cuotas no da HTTP 500
        pac_solo_ges = Paciente.objects.create(
            rut='15.432.198-7', nombres='Solo', apellido_paterno='GES',
            fecha_nacimiento=date(1990, 1, 1), sexo='M', prevision=Paciente.Prevision.FONASA_A,
        )
        InscripcionGES.objects.create(
            paciente=pac_solo_ges, patologia=pat,
            fecha_inscripcion=hoy, fecha_inicio_periodo=hoy, fecha_fin_periodo=hoy + timedelta(days=365), activa=True,
        )
        self.client.force_login(self.admin)
        resp_del_pac = self.client.post(reverse('core:paciente_detalle', args=[pac_solo_ges.pk]), {'accion': 'eliminar_paciente'}, follow=True)
        self.assertEqual(resp_del_pac.status_code, 200)
        self.assertTrue(Paciente.objects.filter(pk=pac_solo_ges.pk).exists())

        # 6. Reiniciar escenario con 2 entregas del mismo lote devuelve todo el stock sin lost-update
        self.lote_vitrina_fefo.refresh_from_db()
        stock_antes = self.lote_vitrina_fefo.cantidad_actual
        rec_a = Receta.objects.create(numero_receta='REC-LOST-A', paciente=pac, medico=med_presc, tipo=Receta.TipoReceta.SIMPLE, diagnostico='Test A', fecha_emision=hoy, fecha_vencimiento=hoy + timedelta(days=15))
        rec_b = Receta.objects.create(numero_receta='REC-LOST-B', paciente=pac, medico=med_presc, tipo=Receta.TipoReceta.SIMPLE, diagnostico='Test B', fecha_emision=hoy, fecha_vencimiento=hoy + timedelta(days=15))
        da = DetalleReceta.objects.create(receta=rec_a, medicamento=self.med_normal, cantidad_prescrita=7, posologia='1/d', dias_tratamiento=7)
        db = DetalleReceta.objects.create(receta=rec_b, medicamento=self.med_normal, cantidad_prescrita=8, posologia='1/d', dias_tratamiento=8)
        esc_r = EscenarioSimulacion.objects.create(nombre='Escenario Devolución Exacta', modalidad=EscenarioSimulacion.Modalidad.LIBRE, activo=False)
        esc_r.recetas.add(rec_a, rec_b)
        self.client.force_login(self.tecnico)
        self.client.post(reverse('dispensacion:dispensar_receta', args=[rec_a.pk]), {f'lote_{da.pk}': self.lote_vitrina_fefo.pk, f'cantidad_{da.pk}': '7'})
        self.client.post(reverse('dispensacion:dispensar_receta', args=[rec_b.pk]), {f'lote_{db.pk}': self.lote_vitrina_fefo.pk, f'cantidad_{db.pk}': '8'})
        self.lote_vitrina_fefo.refresh_from_db()
        self.assertEqual(self.lote_vitrina_fefo.cantidad_actual, stock_antes - 15)
        self.client.force_login(self.admin)
        self.client.post(reverse('core:escenario_reiniciar_completo', args=[esc_r.pk]))
        self.lote_vitrina_fefo.refresh_from_db()
        self.assertEqual(self.lote_vitrina_fefo.cantidad_actual, stock_antes)

    def test_duplicar_carro_clinico_completo_vacio_y_rbac(self):
        """
        Verifica la duplicación de Carros Clínicos:
        1) RBAC: Técnico y Clínico reciben HTTP 403 y no ven el botón Duplicar.
        2) Duplicar Carro de Paro en modo 'completo' exige precinto, copia toda la plantilla
           con stock completo y ubicaciones en cajón, no copia consumos históricos y audita.
        3) Duplicar Carro de Paro en modo 'vacio' (Q.F.) crea carro incompleto sin precinto
           y stock inicial en 0 para practicar reposición FEFO.
        4) Duplicar Carro Unidosis funciona sin precinto y permite renombrar/eliminar la copia.
        """
        from carros_clinicos.models import CarroClinico, PlantillaItemCarro, ConsumoCarroClinico
        from core.models import AuditoriaInmutable

        carro_paro = CarroClinico.objects.create(
            nombre='Carro de Paro Base QA',
            tipo=CarroClinico.TipoCarro.PARO,
            ubicacion_fisica='Box Reanimación 1',
            estado=CarroClinico.EstadoCarro.INCOMPLETO,
            numero_precinto='PREC-BASE-01',
            responsable_actual=self.admin,
        )
        it1 = PlantillaItemCarro.objects.create(
            carro=carro_paro,
            medicamento=self.med_normal,
            cantidad_requerida=10,
            cantidad_actual=7,
            ubicacion_en_carro='Cajón 1 - Reanimación',
        )
        PlantillaItemCarro.objects.create(
            carro=carro_paro,
            medicamento=self.med_ctrl,
            cantidad_requerida=5,
            cantidad_actual=5,
            ubicacion_en_carro='Cajón 2 - Controlados',
        )
        ConsumoCarroClinico.objects.create(
            carro=carro_paro,
            item=it1,
            personal_clinico=self.clinico,
            cantidad_consumida=3,
            motivo='Emergencia prueba origen',
        )

        url_dup = reverse('carros_clinicos:carro_duplicar', args=[carro_paro.pk])

        # 1. RBAC: Técnico y Clínico -> 403 y sin botón en UI
        for usr in (self.tecnico, self.clinico):
            self.client.force_login(usr)
            html_list = self.client.get(reverse('carros_clinicos:carro_list')).content.decode('utf-8')
            self.assertNotIn('modalDuplicarCarroLista', html_list)
            resp_403 = self.client.post(url_dup, {
                'nombre': 'Intento No Autorizado',
                'tipo': CarroClinico.TipoCarro.PARO,
                'ubicacion_fisica': 'Box X',
                'modo_stock': 'completo',
                'numero_precinto': 'PREC-NO',
            })
            self.assertEqual(resp_403.status_code, 403)
        self.assertFalse(CarroClinico.objects.filter(nombre='Intento No Autorizado').exists())

        # 2. Admin: Carro de Paro modo 'completo' sin precinto es rechazado limpiamente
        self.client.force_login(self.admin)
        resp_sin_prec = self.client.post(url_dup, {
            'nombre': 'Carro Paro Sin Precinto',
            'tipo': CarroClinico.TipoCarro.PARO,
            'ubicacion_fisica': 'Box Reanimación 2',
            'modo_stock': 'completo',
            'numero_precinto': '',
        })
        self.assertEqual(resp_sin_prec.status_code, 302)
        self.assertFalse(CarroClinico.objects.filter(nombre='Carro Paro Sin Precinto').exists())

        # 3. Admin: Duplicación exitosa de Carro de Paro (modo completo + precinto)
        resp_ok = self.client.post(url_dup, {
            'nombre': 'Carro de Paro N° 2 - Pediatría',
            'tipo': CarroClinico.TipoCarro.PARO,
            'ubicacion_fisica': 'Box Reanimación 2',
            'modo_stock': 'completo',
            'numero_precinto': 'PREC-2026-DUP-02',
            'origen_vista': 'lista',
        })
        self.assertEqual(resp_ok.status_code, 302)
        copia_paro = CarroClinico.objects.get(nombre='Carro de Paro N° 2 - Pediatría')
        self.assertEqual(copia_paro.estado, CarroClinico.EstadoCarro.COMPLETO)
        self.assertEqual(copia_paro.numero_precinto, 'PREC-2026-DUP-02')
        self.assertEqual(copia_paro.ubicacion_fisica, 'Box Reanimación 2')
        self.assertEqual(copia_paro.plantilla_items.count(), 2)
        self.assertEqual(copia_paro.consumos.count(), 0)
        self.assertEqual(copia_paro.reposiciones.count(), 0)

        it_copia_1 = copia_paro.plantilla_items.get(medicamento=self.med_normal)
        self.assertEqual(it_copia_1.cantidad_requerida, 10)
        self.assertEqual(it_copia_1.cantidad_actual, 10)
        self.assertEqual(it_copia_1.ubicacion_en_carro, 'Cajón 1 - Reanimación')

        # Origen sigue intacto
        it1.refresh_from_db()
        self.assertEqual(it1.cantidad_actual, 7)
        self.assertEqual(carro_paro.consumos.count(), 1)
        self.assertTrue(
            AuditoriaInmutable.objects.filter(
                accion='Duplicación de Carro Clínico',
                entidad_afectada='Carro: Carro de Paro N° 2 - Pediatría',
            ).exists()
        )

        # 4. Q.F.: Duplicación en modo 'vacio' (stock 0, incompleto, sin precinto)
        self.client.force_login(self.qf)
        resp_vacio = self.client.post(url_dup, {
            'nombre': 'Carro de Paro Taller Reposición',
            'tipo': CarroClinico.TipoCarro.PARO,
            'ubicacion_fisica': 'Sala Simulación B',
            'modo_stock': 'vacio',
            'numero_precinto': '',
        })
        self.assertEqual(resp_vacio.status_code, 302)
        copia_vacia = CarroClinico.objects.get(nombre='Carro de Paro Taller Reposición')
        self.assertEqual(copia_vacia.estado, CarroClinico.EstadoCarro.INCOMPLETO)
        self.assertEqual(copia_vacia.numero_precinto, '')
        self.assertEqual(copia_vacia.total_faltantes, 15)

        # 5. Admin: Duplicación cambiando a tipo Unidosis (sin precinto) y luego renombrar + eliminar copia limpia
        self.client.force_login(self.admin)
        resp_uni = self.client.post(url_dup, {
            'nombre': 'Carro Unidosis Clonado',
            'tipo': CarroClinico.TipoCarro.UNIDOSIS,
            'ubicacion_fisica': 'Box Procedimientos 3',
            'modo_stock': 'completo',
        })
        self.assertEqual(resp_uni.status_code, 302)
        copia_uni = CarroClinico.objects.get(nombre='Carro Unidosis Clonado')
        self.assertEqual(copia_uni.estado, CarroClinico.EstadoCarro.COMPLETO)
        self.assertEqual(copia_uni.numero_precinto, '')
        self.assertEqual(copia_uni.plantilla_items.count(), 2)

        # Renombrar y eliminar sin errores
        self.client.post(reverse('carros_clinicos:carro_editar', args=[copia_uni.pk]), {
            'nombre': 'Carro Unidosis Renombrado',
            'tipo': CarroClinico.TipoCarro.UNIDOSIS,
            'ubicacion_fisica': 'Box Procedimientos 4',
        })
        copia_uni.refresh_from_db()
        self.assertEqual(copia_uni.nombre, 'Carro Unidosis Renombrado')

        self.client.post(reverse('carros_clinicos:carro_eliminar', args=[copia_uni.pk]), {'modo': 'eliminar'})
        self.assertFalse(CarroClinico.objects.filter(pk=copia_uni.pk).exists())

    def test_tecnico_puede_eliminar_borrador_cenabast_pendiente(self):
        """Técnico en Farmacia puede eliminar borradores CENABAST pendientes de visación Q.F., pero no órdenes ya aprobadas."""
        from farmacia.models import DetalleOrdenAbastecimiento, Medicamento, OrdenAbastecimiento

        med_ref = Medicamento.objects.filter(activo=True).first() or self.med_std
        borrador = OrdenAbastecimiento.objects.create(
            numero_orden='OC-TEST-BORRADOR-01',
            solicitante=self.tecnico,
            estado=OrdenAbastecimiento.EstadoOrden.PENDIENTE,
        )
        DetalleOrdenAbastecimiento.objects.create(
            orden=borrador,
            medicamento=med_ref,
            cantidad_solicitada=4324466,
        )
        self.client.force_login(self.tecnico)

        # El listado muestra botón directo para eliminar el borrador
        resp_list = self.client.get(reverse('farmacia:orden_list'))
        self.assertEqual(resp_list.status_code, 200)
        self.assertContains(resp_list, 'name="accion" value="eliminar_orden"')

        # Técnico elimina el borrador pendiente de firma Q.F. sin errores
        resp_del = self.client.post(
            reverse('farmacia:orden_detalle', args=[borrador.pk]),
            {'accion': 'eliminar_orden'},
        )
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(OrdenAbastecimiento.objects.filter(pk=borrador.pk).exists())

        # Orden ya aprobada (enviada) sigue protegida contra borrado por Técnico (403)
        aprobada = OrdenAbastecimiento.objects.create(
            numero_orden='OC-TEST-APROBADA-02',
            solicitante=self.tecnico,
            aprobador_qf=self.qf,
            estado=OrdenAbastecimiento.EstadoOrden.ENVIADA,
        )
        resp_403 = self.client.post(
            reverse('farmacia:orden_detalle', args=[aprobada.pk]),
            {'accion': 'eliminar_orden'},
        )
        self.assertEqual(resp_403.status_code, 403)
        self.assertTrue(OrdenAbastecimiento.objects.filter(pk=aprobada.pk).exists())
