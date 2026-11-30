"""Retiring tidy metadata keeps the memory text untouched across a round trip."""
import unittest

from tests import test_qq_official_outbox_migration as migration

BASE = '0136_running_scope_index'
HEAD = '0137_retire_memory_tidy'


class MemoryTidyMigrationTests(unittest.TestCase):
    def test_upgrade_downgrade_and_upgrade_preserve_memory(self):
        schema = migration.owned_schema()
        self.addCleanup(migration.drop, schema)
        migration.migrate(schema, BASE)
        content = '## 人\n### TEST_MEMBER\n- TEST_MEMBER：喜欢 Python（11-18 #42）\n'
        with migration.connect(schema) as conn:
            conn.execute('''INSERT INTO conversation_memory
                (scope_key,content,previous_content,updated_at,tidied_at) VALUES (%s,%s,%s,%s,%s)''',
                ('TEST_SCOPE', content, 'TEST_PREVIOUS', 123, 122))
            conn.execute("INSERT INTO conversation_memory (scope_key,content,updated_at) VALUES ('TEST_EMPTY','',124)")

        for revision, downgrade in ((HEAD, False), (BASE, True), (HEAD, False)):
            with self.subTest(revision=revision, downgrade=downgrade):
                migration.migrate(schema, revision, downgrade=downgrade)
                with migration.connect(schema) as conn:
                    columns = {name: (kind, nullable) for name, kind, nullable in conn.execute('''
                        SELECT column_name,data_type,is_nullable FROM information_schema.columns
                        WHERE table_schema=%s AND table_name='conversation_memory' ''', (schema,))}
                    expected = {'scope_key': ('text', 'NO'), 'content': ('text', 'NO'), 'updated_at': ('bigint', 'NO')}
                    if downgrade:
                        expected.update(previous_content=('text', 'YES'), tidied_at=('bigint', 'YES'))
                        self.assertEqual(conn.execute('SELECT previous_content,tidied_at FROM conversation_memory').fetchall(),
                                         [(None, None), (None, None)])
                    self.assertEqual(columns, expected)
                    self.assertEqual(conn.execute('SELECT scope_key,content,updated_at FROM conversation_memory ORDER BY scope_key').fetchall(),
                                     [('TEST_EMPTY', '', 124), ('TEST_SCOPE', content, 123)])
                    self.assertEqual(conn.execute('SELECT version_num FROM alembic_version').fetchone(), (revision,))
