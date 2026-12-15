"""
Campos Django personalizados con cifrado simétrico transparente Fernet (Ley N° 21.719).
Compatibles 100% con PostgreSQL (RDS) y SQLite, y retrocompatibles con registros
previos almacenados en texto plano.
"""
from django.db import models

from core.utils import cifrar_dato_seguro, descifrar_dato_seguro, es_token_fernet


class EncryptedFernetMixin:
    """Cifra transparentemente al persistir en BD y descifra al leer sin romper datos legados."""

    def from_db_value(self, value, expression, connection):
        if value is None or value == '':
            return value
        return descifrar_dato_seguro(value)

    def to_python(self, value):
        value = super().to_python(value)
        if value is None or value == '':
            return value
        if es_token_fernet(value):
            return descifrar_dato_seguro(value)
        return value

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if value is None or value == '':
            return value
        return cifrar_dato_seguro(value)


class EncryptedCharField(EncryptedFernetMixin, models.CharField):
    """CharField con cifrado Fernet transparente (amplía almacenamiento para tokens >= 100 chars)."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('max_length', 255)
        super().__init__(*args, **kwargs)


class EncryptedTextField(EncryptedFernetMixin, models.TextField):
    """TextField con cifrado Fernet transparente (sin límite de largo en PostgreSQL)."""
    pass
