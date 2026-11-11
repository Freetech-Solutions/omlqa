#!/bin/sh

# Define una función para enviar una respuesta HTML
send_response() {
  cat <<EOF
Content-type: text/html

<!DOCTYPE html>
<html>
<head>
  <title>Resultado</title>
</head>
<body>
  <h1>$1</h1>
  <p>$2</p>
  <a href="/">Regresar al inicio</a>
</body>
</html>
EOF
}

# Borra keys que matchean un patrón en un DB Redis (SCAN + DEL en batch).
# Uso: redis_del_pattern <db> <pattern>
redis_del_pattern() {
  db="$1"
  pattern="$2"
  keys=$(redis-cli -h "$REDIS_HOST_EFF" -p "$REDIS_PORT_EFF" -n "$db" --raw --scan --pattern "$pattern" 2>/dev/null)
  if [ -n "$keys" ]; then
    # shellcheck disable=SC2086
    echo "$keys" | xargs redis-cli -h "$REDIS_HOST_EFF" -p "$REDIS_PORT_EFF" -n "$db" DEL >/dev/null 2>&1 || return 1
  fi
  return 0
}

# Equivalente a reiniciar_estadisticas_calldata() + clean_dashboard_redis (DB2)
# y cola live QUEUE-SIZE/QUEUE + VOICEBOT-CALLS (DB0, las escribe el ACD).
# No usa docker/Django: el CGI corre dentro de nginxcgi (solo redis-cli + psql).
reset_redis_realtime() {
  REDIS_HOST_EFF="${REDIS_HOSTNAME:-${REDIS_HOST:-redis}}"
  REDIS_PORT_EFF="${REDIS_PORT:-6379}"
  db2="${REDIS_CALLDATA_DB:-2}"
  db0="${REDIS_OML_DB:-0}"

  if ! command -v redis-cli >/dev/null 2>&1; then
    echo "redis-cli no disponible" >&2
    return 1
  fi

  if ! redis-cli -h "$REDIS_HOST_EFF" -p "$REDIS_PORT_EFF" -n "$db2" PING >/dev/null 2>&1; then
    echo "No se pudo conectar a Redis ${REDIS_HOST_EFF}:${REDIS_PORT_EFF} DB${db2}" >&2
    return 1
  fi

  # DB2: hashes/listas de stats realtime (supervisión entrantes/salientes, dispositions, whatsapp, agentdata)
  for pattern in \
    'OML:CALLDATA:*' \
    'OML:DISPOSITIONDATA:*' \
    'OML:AGENTDATA:*' \
    'OML:WHATSAPP:CAMP:*'
  do
    redis_del_pattern "$db2" "$pattern" || return 1
  done

  # DB0: cola en espera y cupos voicebot (ari-app escribe aquí; la UI de supervisión los lee)
  for pattern in \
    'OML:CALLDATA:QUEUE-SIZE:*' \
    'OML:CALLDATA:QUEUE:*' \
    'OML:CALLDATA:VOICEBOT-CALLS:*' \
    'OML:SUPERVISION_CAMPAIGN:*'
  do
    redis_del_pattern "$db0" "$pattern" || return 1
  done

  return 0
}

# Intenta ejecutar los comandos redirigiendo su salida a /dev/null
if
   PGPASSWORD=${PGPASSWORD} psql -U omnileads -h ${PGHOST} -d omnileads -c 'DELETE FROM interactions_summary' > /dev/null 2>&1 &&
   PGPASSWORD=${PGPASSWORD} psql -U omnileads -h ${PGHOST} -d omnileads -c 'DELETE FROM interaction_transfers' > /dev/null 2>&1 &&
   PGPASSWORD=${PGPASSWORD} psql -U omnileads -h ${PGHOST} -d omnileads -c 'DELETE FROM reportes_app_agentactivityeventv2' > /dev/null 2>&1 &&
   PGPASSWORD=${PGPASSWORD} psql -U omnileads -h ${PGHOST} -d omnileads -c 'DELETE FROM ominicontacto_app_respuestaformulariogestion' > /dev/null 2>&1 &&
   PGPASSWORD=${PGPASSWORD} psql -U omnileads -h ${PGHOST} -d omnileads -c 'DELETE FROM ominicontacto_app_auditoriacalificacion' > /dev/null 2>&1 &&
   PGPASSWORD=${PGPASSWORD} psql -U omnileads -h ${PGHOST} -d omnileads -c 'DELETE FROM ominicontacto_app_calificacioncliente' > /dev/null 2>&1 &&
   reset_redis_realtime; then
  send_response "Exito" "Postgres limpio. Redis realtime reseteado: DB2 (CALLDATA/DISPOSITION/AGENTDATA/WHATSAPP) y DB0 (QUEUE/VOICEBOT/SUPERVISION_CAMPAIGN)."
else
  send_response "Fallo" "Hubo un error al eliminar los registros. Por favor, revisa los logs para más detalles."
fi
