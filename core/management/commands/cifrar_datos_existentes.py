"""
Comando idempotente para cifrar con Fernet (Ley N° 21.719) los registros
existentes en BD que aún estén almacenados en texto plano en campos sensibles
no buscables:
  - Paciente: telefono, direccion
  - TerceroAutorizado: telefono
  - Usuario: totp_secret
"""
from django.core.management.base import BaseCommand
from django.db import connection, transaction

from core.models import Paciente, Usuario
from core.utils import es_token_fernet
from dispensacion.models import TerceroAutorizado


class Command(BaseCommand):
    help = (
        'Cifra con Fernet (Ley N° 21.719) los registros existentes en texto plano '
        'de Paciente (telefono, direccion), TerceroAutorizado (telefono) y Usuario (totp_secret). '
        'Es 100% idempotente.'
    )

    def _cifrar_tabla(self, model_cls, columnas):
        """
        Lee valores crudos directamente desde BD (evitando from_db_value) para detectar
        solo registros que aún no comienzan con 'gAAAAAB', y los actualiza vía ORM
        para que EncryptedField aplique el cifrado Fernet de forma portable (PostgreSQL/SQLite).
        """
        table_name = model_cls._meta.db_table
        quote = connection.ops.quote_name
        cols_sql = ', '.join(quote(c) for c in ['id', *columnas])
        sql = f'SELECT {cols_sql} FROM {quote(table_name)}'

        cifrados = 0
        ya_cifrados = 0
        vacios = 0

        with connection.cursor() as cursor:
            cursor.execute(sql)
            filas = cursor.fetchall()

        with transaction.atomic():
            for fila in filas:
                pk = fila[0]
                valores_raw = fila[1:]
                por_actualizar = {}
                tiene_cifrado = False
                tiene_texto = False

                for col, raw_val in zip(columnas, valores_raw):
                    if raw_val is None or raw_val == '':
                        continue
                    tiene_texto = True
                    if es_token_fernet(raw_val):
                        tiene_cifrado = True
                    else:
                        por_actualizar[col] = raw_val

                if por_actualizar:
                    model_cls.objects.filter(pk=pk).update(**por_actualizar)
                    cifrados += 1
                elif tiene_cifrado:
                    ya_cifrados += 1
                elif not tiene_texto:
                    vacios += 1

        return cifrados, ya_cifrados, vacios

    def handle(self, *args, **options):
        objetivos = [
            ('Paciente', Paciente, ['telefono', 'direccion']),
            ('TerceroAutorizado', TerceroAutorizado, ['telefono']),
            ('Usuario', Usuario, ['totp_secret']),
        ]

        total_cifrados = 0
        total_ya_cifrados = 0

        self.stdout.write(self.style.NOTICE('=== Cifrado Fernet de datos sensibles existentes (Ley 21.719) ==='))
        for nombre, modelo, columnas in objetivos:
            cifrados, ya_cifrados, vacios = self._cifrar_tabla(modelo, columnas)
            total_cifrados += cifrados
            total_ya_cifrados += ya_cifrados
            self.stdout.write(
                f'  - {nombre} ({", ".join(columnas)}): '
                f'{cifrados} cifrado(s), {ya_cifrados} ya cifrado(s), {vacios} vacío(s).'
            )

        self.stdout.write(self.style.SUCCESS(
            f'[OK] Proceso completado: {total_cifrados} registro(s) cifrado(s) en esta ejecución '
            f'({total_ya_cifrados} ya protegidos previamente).'
        ))
