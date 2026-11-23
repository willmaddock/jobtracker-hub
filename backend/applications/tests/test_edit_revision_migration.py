"""Additive revision migration preserves populated rows and related evidence."""
import tempfile
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone
from unittest import skipUnless
from django.db import connection


class EditRevisionMigrationTests(TransactionTestCase):
    @skipUnless(connection.vendor == 'postgresql', 'PostgreSQL-only populated upgrade')
    def test_postgres_populated_upgrade(self):
        # The guarded runner owns this disposable database; never a development DB.
        old_target = [('applications','0010_retained_review_creation_result')]
        target = [('applications','0011_application_edit_revision')]
        executor = MigrationExecutor(connection)
        try:
            executor.migrate(old_target)
            old = executor.loader.project_state(old_target).apps
            user = old.get_model('accounts','User').objects.create(username='pg-upgrade-fictional')
            ws = old.get_model('accounts','Workspace').objects.create(owner_id=user.pk,name='PG preserved')
            app = old.get_model('applications','Application').objects.create(
                workspace_id=ws.pk,section='applications',company='Keep',role_label='Keep role',status='applied')
            old.get_model('applications','Override').objects.create(application_id=app.pk,notes='Keep notes',manual_status='ghosted')
            old.get_model('applications','StatusHistory').objects.create(application_id=app.pk,status='ghosted',changed_at=timezone.now())
            models = [('applications','Application'),('applications','Override'),('applications','StatusHistory')]
            before = {m:list(old.get_model(*m).objects.order_by('pk').values()) for m in models}
            executor = MigrationExecutor(connection);executor.migrate(target)
            new = executor.loader.project_state(target).apps
            for model in models:
                after = list(new.get_model(*model).objects.order_by('pk').values())
                if model[1] == 'Application':
                    for row in after:self.assertEqual(row.pop('edit_revision'),0)
                self.assertEqual(before[model],after,model)
        finally:
            MigrationExecutor(connection).migrate(target)

    def test_populated_upgrade_only_adds_zero_revision(self):
        # A separate disposable SQLite connection, including when default is PostgreSQL.
        alias = 'edit_revision_migration_fixture'
        original = self.databases
        with tempfile.TemporaryDirectory(prefix='jth-edit-migration-') as temp:
            config = dict(connections['default'].settings_dict)
            config.update(NAME=temp+'/fixture.sqlite3',ENGINE='django.db.backends.sqlite3',OPTIONS={})
            type(self).databases = self.databases | {alias}
            connections.databases[alias] = config
            db = connections[alias]
            try:
                old_target = [('applications','0010_retained_review_creation_result')]
                executor = MigrationExecutor(db)
                executor.migrate(old_target)
                old = executor.loader.project_state(old_target).apps
                def create(app,model,**values):
                    return old.get_model(app,model).objects.using(alias).create(**values)
                user = create('accounts','User',username='migration-fictional')
                ws = create('accounts','Workspace',owner_id=user.pk,name='Preserved')
                for i in range(2):
                    app = create('applications','Application',workspace_id=ws.pk,company='Repeated',role_label='Role',
                        section='applications',status='interviewing',trashed_at=timezone.now() if i else None)
                    create('applications','Override',application_id=app.pk,notes='Preserve notes',manual_status='ghosted',archived=bool(i))
                    create('applications','StatusHistory',application_id=app.pk,status='ghosted',changed_at=timezone.now())
                tables = [('accounts','Workspace'),('applications','Application'),('applications','Override'),('applications','StatusHistory')]
                before = {t:list(old.get_model(*t).objects.using(alias).order_by('pk').values()) for t in tables}
                target = [('applications','0011_application_edit_revision')]
                executor = MigrationExecutor(db);executor.migrate(target)
                new = executor.loader.project_state(target).apps
                for table in tables:
                    after = list(new.get_model(*table).objects.using(alias).order_by('pk').values())
                    if table[1] == 'Application':
                        for row in after:
                            self.assertEqual(row.pop('edit_revision'),0)
                    self.assertEqual(before[table],after,table)
            finally:
                db.close()
                del connections[alias]
                del connections.databases[alias]
                type(self).databases = original
