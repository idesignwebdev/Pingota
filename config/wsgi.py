import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# Only the serving process runs background work. AppConfig.ready() also runs
# for every manage.py command, so a management command must not start the
# sweeper; that used to race migrations and the test runner.
os.environ["PINGOTA_WEB_PROCESS"] = "1"

application = get_wsgi_application()
