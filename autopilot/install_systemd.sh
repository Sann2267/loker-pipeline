#!/usr/bin/env bash
# systemd units of the loker autopilot (Ubuntu VPS, since 2026-12-06). Run once as root:
#   bash /opt/loker/autopilot/install_systemd.sh
# Same jobs as install_tasks.ps1 on the old Windows VPS:
#   loker-autopilot.timer   a tick every 10 minutes (clean, portal, WhatsApp)
#   loker-telegram.service  the Telegram listener, restarted when it stops
#   loker-flyer.service     flyers the owner sends to the bot (started by the listener)
# The tick runs under Xvfb: WhatsApp Web gets a real (virtual) screen, not headless Chrome.
# Only loker-* units are written; nothing else on this shared VPS is touched.
set -euo pipefail
DIR=/opt/loker/autopilot
PY=/opt/loker/venv/bin/python

cat > /etc/systemd/system/loker-autopilot.service <<EOF
[Unit]
Description=Loker autopilot tick: batch -> clean -> portal -> WhatsApp ($DIR)

[Service]
Type=oneshot
WorkingDirectory=$DIR
ExecStart=/usr/bin/xvfb-run -a -s "-screen 0 1366x1000x24" $PY $DIR/autopilot.py tick
TimeoutStartSec=14h
Nice=5
EOF

cat > /etc/systemd/system/loker-autopilot.timer <<EOF
[Unit]
Description=Loker autopilot every 10 minutes

[Timer]
OnCalendar=*:0/10
AccuracySec=10s

[Install]
WantedBy=timers.target
EOF

cat > /etc/systemd/system/loker-telegram.service <<EOF
[Unit]
Description=Loker Telegram bot: answers commands within seconds (autopilot.py listen)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$PY $DIR/autopilot.py listen
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/loker-eval.service <<EOF
[Unit]
Description=Loker: score every AI model on the gold set, results to Telegram (/eval)

[Service]
Type=oneshot
WorkingDirectory=$DIR
ExecStart=/bin/bash $DIR/eval_models.sh
TimeoutStartSec=3h
Nice=10
EOF

cat > /etc/systemd/system/loker-flyer.service <<EOF
[Unit]
Description=Loker: hand-sent flyers (dup check, OCR, text+vision clean, draft, edit, publish)

[Service]
Type=oneshot
WorkingDirectory=$DIR
ExecStart=$PY $DIR/flyer.py run
TimeoutStartSec=3h
Nice=5
EOF

systemctl daemon-reload
systemctl list-unit-files 'loker-*' --no-pager
