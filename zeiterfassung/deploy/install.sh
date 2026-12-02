set -e
cd /opt/zeiterfassung
# Aufräumen: alte Sicherungskopien aus dem Programmordner (bleiben in der Git-Historie)
rm -f app/templates/*.bak app/templates/*.backup-* app/templates/adminbackup.html \
      app/templates/indexbackup.html app/templates/.index.html.swp \
      app/static/js/appbackup.js app/static/css/stylebackup.css
chmod +x deploy/backup.sh

# Terminal-Token (einmalig erzeugen)
if [ ! -f /etc/zeiterfassung.env ]; then
  echo "ZEITERFASSUNG_TERMINAL_TOKEN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')" > /etc/zeiterfassung.env
  chmod 640 /etc/zeiterfassung.env
  chgrp zeit /etc/zeiterfassung.env
fi

runuser -u zeit -- .venv/bin/pip install -q weasyprint
runuser -u zeit -- .venv/bin/pip freeze > requirements.txt

cat > /etc/systemd/system/zeiterfassung.service <<'EOF'
[Unit]
Description=Zeiterfassung Backend
After=network.target

[Service]
Type=simple
User=zeit
WorkingDirectory=/opt/zeiterfassung
EnvironmentFile=/etc/zeiterfassung.env
ExecStart=/opt/zeiterfassung/.venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/zeiterfassung-backup.service <<'EOF'
[Unit]
Description=Zeiterfassung Datenbanksicherung

[Service]
Type=oneshot
User=zeit
ExecStart=/opt/zeiterfassung/deploy/backup.sh
EOF

cat > /etc/systemd/system/zeiterfassung-backup.timer <<'EOF'
[Unit]
Description=Zeiterfassung Datenbanksicherung täglich

[Timer]
OnCalendar=*-*-* 23:30
Persistent=true

[Install]
WantedBy=timers.target
EOF

chown -R zeit:zeit /opt/zeiterfassung
systemctl daemon-reload
systemctl enable --now zeiterfassung-backup.timer
systemctl restart zeiterfassung.service
sleep 4
systemctl is-active zeiterfassung.service
