"""Upsert writer against real PostgreSQL catalog reflection."""
import os
import uuid
import warnings

import pandas as pd
import pytest
import sqlalchemy as sa

from sportsbet.ingestion.upsert import upsert_rows

pytestmark = pytest.mark.skipif(not os.environ.get('SPORTSBET_TEST_DATABASE_URL'),
    reason='Disposable PostgreSQL required')


def test_upsert_binds_reflected_types_without_constraint_reflection_warnings():
    name = f'upsert_probe_{uuid.uuid4().hex[:12]}'
    engine = sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    try:
        with engine.begin() as conn:
            conn.execute(sa.text(f'CREATE TABLE public.{name} (id integer PRIMARY KEY, '
                'value integer, label text)'))
            # Mirrors the production evidence constraints added NOT VALID.
            conn.execute(sa.text(f'ALTER TABLE public.{name} ADD CONSTRAINT {name}_value '
                'CHECK (value >= 0) NOT VALID'))
        write = upsert_rows(['id'])
        # An all-null column makes pandas infer VARCHAR; the writer must bind INTEGER.
        first = pd.DataFrame({'id': [1, 2], 'value': [None, None], 'label': ['a', 'b']})
        corrected = pd.DataFrame({'id': [2], 'value': [7], 'label': ['b2']})
        with warnings.catch_warnings():
            warnings.simplefilter('error', sa.exc.SAWarning)
            with engine.begin() as conn:
                first.to_sql(name, conn, schema='public', if_exists='append', index=False, method=write)
            with engine.begin() as conn:
                corrected.to_sql(name, conn, schema='public', if_exists='append', index=False,
                    method=upsert_rows(['id']))
        with engine.connect() as conn:
            rows = conn.execute(sa.text(f'SELECT id, value, label FROM public.{name} ORDER BY id')).all()
        assert rows == [(1, None, 'a'), (2, 7, 'b2')]
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text(f'DROP TABLE IF EXISTS public.{name}'))
        engine.dispose()
