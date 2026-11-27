"""Encrypt Profile.github_access_token at rest.

1. Change the column to EncryptedTextField (a TextField, because Fernet
   ciphertext is longer than the original 255-char limit).
2. Re-save every existing token so plain-text values are encrypted.
   EncryptedTextField reads legacy plain-text values unchanged, so existing
   tokens keep working before, during and after this migration.
"""
from django.db import migrations

import api.fields


def encrypt_existing_tokens(apps, schema_editor):
    Profile = apps.get_model('api', 'Profile')
    for profile in Profile.objects.exclude(github_access_token='').iterator():
        # Reading returns plain text (legacy) and saving encrypts it.
        profile.save(update_fields=['github_access_token'])


def decrypt_existing_tokens(apps, schema_editor):
    Profile = apps.get_model('api', 'Profile')
    table = Profile._meta.db_table
    quote = schema_editor.connection.ops.quote_name
    with schema_editor.connection.cursor() as cursor:
        for profile in Profile.objects.exclude(github_access_token='').iterator():
            # Write the decrypted value with raw SQL so it is not re-encrypted.
            cursor.execute(
                f"UPDATE {quote(table)} SET {quote('github_access_token')} = %s WHERE {quote('id')} = %s",
                [profile.github_access_token, profile.pk],
            )


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0002_profile_github_access_token_profile_last_github_sync_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='profile',
            name='github_access_token',
            field=api.fields.EncryptedTextField(blank=True),
        ),
        migrations.RunPython(encrypt_existing_tokens, decrypt_existing_tokens),
    ]
