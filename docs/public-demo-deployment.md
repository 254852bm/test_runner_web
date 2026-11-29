# Развёртывание публичного демо TestRun

## Важное разделение

Публичное демо работает отдельным Gunicorn/systemd-процессом на `127.0.0.1:8001`, с собственной SQLite-БД и каталогом файлов в `/var/lib/testrun-demo`. Production-сервис `testrunner`, его база и его `instance/` не переключаются в DEMO_MODE.

## Подготовка на сервере

После обновления кода до коммита с этими файлами:

```bash
cd /root/project_git
bash scripts/setup_public_demo.sh
```

Скрипт:
- проверяет наличие production DB и виртуального окружения;
- отказывается перезаписывать существующий demo env или systemd units;
- создаёт отдельные каталоги с правами 700;
- генерирует отдельный случайный Flask SECRET_KEY;
- записывает конфигурацию в `/etc/testrun-demo.env` с правами 600;
- создаёт и запускает отдельный demo service на loopback-порту 8001;
- включает таймер очистки каждые пять минут.

Скрипт не изменяет production `.env`, production DB, production service или Nginx.

## Первичная проверка до публикации

Оставить demo недоступным из интернета и проверить через SSH-туннель:

```powershell
ssh -L 5002:127.0.0.1:8001 root@91.230.95.23
```

Затем открыть `http://127.0.0.1:5002/` в приватном окне. Проверить создание демо-сессии, отдельный пример проекта, создание собственного проекта, ручной прогон, историю и PDF. Не использовать реальные данные.

На сервере проверить:

```bash
systemctl is-active testrun-demo
systemctl is-active testrun-demo-cleanup.timer
journalctl -u testrun-demo -n 50 --no-pager
systemctl start testrun-demo-cleanup.service
journalctl -u testrun-demo-cleanup -n 30 --no-pager
```

## Публичная публикация

До выдачи публичной ссылки необходимо:
1. Создать DNS-запись `demo` для домена проекта.
2. Выпустить HTTPS-сертификат для demo-хоста.
3. Настроить Nginx на проксирование demo-хоста на `http://127.0.0.1:8001`. Nginx должен перезаписывать `X-Forwarded-For` и передавать `X-Forwarded-Proto https`; сервис настроен доверять одному proxy.
4. В production `.env` добавить только публичный URL демо в `PUBLIC_DEMO_URL` (например, `https://demo.<ваш-домен>/`), затем перезапустить основной сервис.
5. Проверить обе среды в приватных окнах и убедиться, что обычный production login и данные не изменились.

Не включать `DEMO_MODE` в основной `testrunner.service`. Не направлять demo-host на порт 8000. Не публиковать порт 8001 напрямую в firewall.

## Эксплуатация

Очистка выполняется таймером systemd каждые пять минут. Проверять её можно через `systemctl list-timers testrun-demo-cleanup.timer` и журнал `journalctl -u testrun-demo-cleanup`. Demo-БД и файлы принадлежат только demo deployment.
