"""Angee deployment policy around the separately owned compiler configure seam."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _probe(source: str, directory: Path) -> None:
    environment = {
        key: value for key, value in os.environ.items()
        if not key.startswith(('ANGEE_', 'YAMLCONF_', 'SENTRY_'))
        and key not in {'DATABASE_URL', 'CACHE_URL', 'CELERY_BROKER_URL'}
    }
    result = subprocess.run(
        [sys.executable, '-c', source, str(directory)],
        env={**environment, 'PYTHONPATH': os.pathsep.join(filter(None, (
            str(ROOT / 'src'), os.environ.get('PYTHONPATH'),
        )))},
        text=True, capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr


_SEAM = '''
import sys, os
from pathlib import Path
root = Path(sys.argv[1])
# Only the boundary is substituted: native yamlconf/environ/Sentry owners run.
# Compiler closure, snapshot and receipt behavior are tested in its own repo.
import django_compose.conf as native
from django_compose.autoreload import inputs
native.configure = lambda namespace: None
from angee.base.conf import configure
'''


def test_overlays_preserve_native_append_and_python_declarations(tmp_path: Path) -> None:
    _probe(_SEAM + r'''
source = root / 'source'
project = root / 'project'
source.mkdir()
project.mkdir()
(source / 'settings.yaml').write_text('VALUES:append: [source]\n')
(project / 'settings.yaml').write_text('VALUES:append: [project]\n')
final = root / 'final.yaml'
final.write_text('VALUES:append: [final]\n')
os.environ.update(ANGEE_PROJECT_DIR=str(project), YAMLCONF_CONFFILE=str(final))
authored = {'nested': {'value': 'original'}}
namespace = {'__name__':'settings', '__file__':str(source / 'settings.py'), 'VALUES':['python'], 'AUTHORED':authored,
             'COMPOSE_WATCH_PATHS':(root/'authored-watch',)}
configure(namespace)
assert namespace['VALUES'] == ['python', 'source', 'project', 'final'], namespace['VALUES']
assert authored == {'nested': {'value': 'original'}}
assert namespace['COMPOSE_COMPONENT_GROUP'] == 'angee.addons'
assert namespace['COMPOSE_ENV_PREFIXES'] == ('ANGEE_',)
assert inputs.files == {source/'settings.yaml', project/'settings.yaml', final, project/'.env'}
assert namespace['COMPOSE_WATCH_PATHS']==(root/'authored-watch',)
''', tmp_path)


def test_dotenv_urls_pool_cache_origin_and_process_environment_precedence(tmp_path: Path) -> None:
    _probe(_SEAM + r'''
(root / '.env').write_text('DATABASE_URL=postgres://user:pass@localhost:5432/example\nANGEE_DB_POOL=true\nANGEE_DB_POOL_MAX_SIZE=3\nCACHE_URL=locmemcache://policy\nCELERY_BROKER_URL=redis://localhost:6379/4\nANGEE_PUBLIC_ORIGIN=https://example.test\nPRESERVE=dotenv\n')
os.environ['PRESERVE'] = 'process'
namespace = {'__name__':'settings', '__file__':str(root/'settings.py')}
configure(namespace)
assert os.environ['PRESERVE'] == 'process'
database = namespace['DATABASES']['default']
assert database['ENGINE'] == 'django.db.backends.postgresql'
assert database['OPTIONS']['options'] == '-c jit=off'
assert database['OPTIONS']['pool'] == {'min_size':0, 'max_size':3, 'timeout':5.0}
assert namespace['CACHES']['default']['BACKEND'] == 'django.core.cache.backends.locmem.LocMemCache'
assert namespace['CELERY_BROKER_URL'] == 'redis://localhost:6379/4'
# The dotenv origin reaches the compiler's ANGEE_ environment overlay, which
# resolves base's ANGEE_PUBLIC_ORIGIN; base's autoconfig then trusts it for CSRF.
assert os.environ['ANGEE_PUBLIC_ORIGIN'] == 'https://example.test'
assert namespace['CSRF_TRUSTED_ORIGINS'] == []
''', tmp_path)


def test_operator_database_secret_supplies_the_host_url(tmp_path: Path) -> None:
    _probe(_SEAM + r'''
(root / '.env').write_text(
    'ANGEE_SECRET_DJANGO_DATABASE="postgres://user:pass@127.0.0.1:5433/example"\n'
    'ANGEE_SECRET_SECRET_KEY="operator-test-key"\n'
)
source = {'__name__': 'settings', '__file__': str(root / 'settings.py')}
namespace = source.copy()
configure(namespace)
database = namespace['DATABASES']['default']
assert (database['HOST'], database['PORT'], database['NAME']) == ('127.0.0.1', 5433, 'example')
assert namespace['SECRET_KEY'] == 'operator-test-key'
os.environ['DATABASE_URL'] = 'sqlite:///override.sqlite3'
os.environ['YAMLCONF_SECRET_KEY'] = 'process-test-key'
namespace = source.copy()
configure(namespace)
assert namespace['DATABASES']['default']['NAME'] == 'override.sqlite3'
assert namespace['SECRET_KEY'] == 'process-test-key'
''', tmp_path)


def test_postgresql_sessions_run_without_jit_unless_the_url_sets_it(tmp_path: Path) -> None:
    # PostgreSQL applies the last setting it is given, so a URL's own options follow
    # `-c jit=off` untouched: an explicit `jit` wins, and any other setting (one whose
    # name holds "jit", a value ending in a backslash) leaves JIT off.
    _probe(_SEAM + r'''
url = 'postgres://user:pass@localhost:5432/example'
cases = {
    url: '-c jit=off',
    url + '?options=-c%20lock_timeout%3D1234': '-c jit=off -c lock_timeout=1234',
    url + '?options=-c%20jit%3Don': '-c jit=off -c jit=on',
    url + '?options=--jit%3Don': '-c jit=off --jit=on',
    url + '?options=-c%20jit_above_cost%3D100000': '-c jit=off -c jit_above_cost=100000',
    url + '?options=-c%20application_name%3Dfoo%5C': '-c jit=off -c application_name=foo\\',
    'postgis://user:pass@localhost:5432/example': '-c jit=off',
}
for database_url, expected in cases.items():
    os.environ['DATABASE_URL'] = database_url
    namespace = {'__name__':'settings', '__file__':str(root/'settings.py')}
    configure(namespace)
    assert namespace['DATABASES']['default']['OPTIONS']['options'] == expected, namespace['DATABASES']
os.environ['DATABASE_URL'] = f'sqlite:///{root}/example.sqlite3'
namespace = {'__name__':'settings', '__file__':str(root/'settings.py')}
configure(namespace)
assert 'OPTIONS' not in namespace['DATABASES']['default'], namespace['DATABASES']
''', tmp_path)


def test_postgresql_engines_are_the_ones_django_environ_selects_for_its_postgresql_schemes() -> None:
    import environ

    from angee.base.conf import _POSTGRESQL_ENGINES

    assert _POSTGRESQL_ENGINES == {environ.Env.DB_SCHEMES[scheme] for scheme in environ.Env.POSTGRES_FAMILY}


def test_explicit_databases_and_caches_win_over_urls(tmp_path: Path) -> None:
    _probe(_SEAM + r'''
os.environ.update(DATABASE_URL='sqlite:///ignored.sqlite3', CACHE_URL='locmemcache://ignored')
databases = {'default':{'ENGINE':'django.db.backends.sqlite3', 'NAME':':memory:'}}
caches = {'default':{'BACKEND':'django.core.cache.backends.dummy.DummyCache'}}
namespace = {'__name__':'settings','__file__':str(root/'settings.py'),'DATABASES':databases,'CACHES':caches}
configure(namespace)
assert namespace['DATABASES'] == databases
assert namespace['CACHES'] == caches
''', tmp_path)


def test_failed_yaml_reports_all_candidates_before_reading_including_dotenv_override(tmp_path: Path) -> None:
    _probe(_SEAM + r'''
from django.core.exceptions import ImproperlyConfigured
from unittest.mock import patch
import django_yamlconf
import environ
source=root/'source'
project=root/'project'
source.mkdir()
project.mkdir()
os.environ['ANGEE_PROJECT_DIR']=str(project)
final=root/'absent-final.yaml'
(project/'.env').write_text(f'YAMLCONF_CONFFILE={final}\n')
(source/'settings.yaml').write_text('INSTALLED_APPS: [unterminated\n')
namespace={'__name__':'settings','__file__':str(source/'settings.py')}
original_read=django_yamlconf.load_conffile
original_env_read=environ.Env.read_env
def read_env(*args,**kwargs):
    assert inputs.files=={source/'settings.yaml',project/'settings.yaml',project/'.env'}
    return original_env_read(*args,**kwargs)
def read(*args,**kwargs):
    assert inputs.files=={source/'settings.yaml',project/'settings.yaml',project/'.env',final}
    return original_read(*args,**kwargs)
with (
    patch.object(environ.Env,'read_env',side_effect=read_env),
    patch.object(django_yamlconf,'load_conffile',read),
):
    try:
        configure(namespace)
    except ImproperlyConfigured:
        pass
    else:
        raise AssertionError('malformed YAML accepted')
assert inputs.files=={source/'settings.yaml',project/'settings.yaml',project/'.env',final}
assert not (project/'settings.yaml').exists() and not final.exists()
assert 'COMPOSE_WATCH_PATHS' not in namespace
''', tmp_path)


def test_sentry_receives_contributed_policy_before_composition_failure_propagates(tmp_path: Path) -> None:
    _probe(_SEAM + r'''
from unittest.mock import patch
os.environ['SENTRY_DSN']='https://public@example.test/1'
def compose(namespace):
    namespace['SENTRY_DISABLED_INTEGRATIONS'] = ['policy']
    raise RuntimeError('native compose failed')
native.configure=compose
with patch('sentry_sdk.is_initialized', return_value=False), patch('sentry_sdk.init') as start:
    try:
        configure({'__name__':'settings','__file__':str(root/'settings.py')})
    except RuntimeError as error:
        assert str(error) == 'native compose failed'
    else:
        raise AssertionError('compose failure swallowed')
    from angee.base.conf import _SENTRY_DATA_COLLECTION
    start.assert_called_once()
    options = start.call_args.kwargs
    assert options['disabled_integrations'] == ['policy']
    assert options['data_collection'] == _SENTRY_DATA_COLLECTION
    assert (options['max_request_body_size'], options['attach_stacktrace']) == ('never', False)
    [logs] = options['integrations']
    assert (type(logs).__name__, logs._logs_handler, logs._event_handler.level) == ('LoggingIntegration', None, 40)
''', tmp_path)


def test_native_provenance_reaches_compiler_validation(tmp_path: Path) -> None:
    _probe(_SEAM + r'''
os.environ['YAMLCONF_INSTALLED_APPS'] = 'acme.invoice'
seen=[]
def compose(namespace):
    seen.append(namespace['_YAMLCONF_ATTRIBUTES'])
    raise RuntimeError('native validation verdict')
native.configure=compose
try:
    configure({'__name__':'settings','__file__':str(root/'settings.py')})
except RuntimeError as error:
    assert str(error)=='native validation verdict'
else:
    raise AssertionError('native validation was not called')
assert seen[0]['INSTALLED_APPS']['source']=='**ENVIRONMENT**'
''', tmp_path)


def test_native_yamlconf_handoff_retains_transitive_environment_evidence(tmp_path: Path) -> None:
    _probe(r'''
import os,sys
from pathlib import Path
from unittest.mock import patch
from django.core.exceptions import ImproperlyConfigured
import django_compose.conf as native
from angee.base.conf import configure
root=Path(sys.argv[1])
(root/'settings.yaml').write_text(
    "INSTALLED_APPS: []\nCUSTOM_INPUT:\n  nested: ['{TASK_INPUT}']\n"
    "COMPOSE_FINGERPRINT_SETTINGS: [CUSTOM_INPUT]\n"
)
os.environ['YAMLCONF_TASK_INPUT']='environment'
namespace={
    '__name__':'settings','__file__':str(root/'settings.py'),
    'COMPOSE_OUTPUT_DIR':root/'runtime','COMPOSE_OUTPUT_MODULE':'runtime',
}
with patch.object(native,'configure',wraps=native.configure) as delegate:
    try:
        configure(namespace)
    except ImproperlyConfigured as error:
        assert 'CUSTOM_INPUT' in str(error) and 'TASK_INPUT' in str(error) and 'environment' in str(error),str(error)
    else:
        raise AssertionError('transitive structural environment input was accepted')
    delegate.assert_called_once_with(namespace)
record=namespace['_YAMLCONF_ATTRIBUTES']['CUSTOM_INPUT']
assert record['value']=={'nested':['{TASK_INPUT}']},record
assert record['evalue']=={'nested':['environment']},record
''', tmp_path)
