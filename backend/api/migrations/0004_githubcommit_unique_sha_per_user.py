from django.db import migrations, models


class Migration(migrations.Migration):
    """Commit SHAs were globally unique, so two users syncing the same repo
    collided. Make the SHA unique per user instead."""

    dependencies = [
        ('api', '0003_encrypt_github_access_token'),
    ]

    operations = [
        migrations.AlterField(
            model_name='githubcommit',
            name='sha',
            field=models.CharField(max_length=40),
        ),
        migrations.AddConstraint(
            model_name='githubcommit',
            constraint=models.UniqueConstraint(fields=('user', 'sha'), name='unique_commit_sha_per_user'),
        ),
    ]
