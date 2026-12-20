#!/usr/bin/env bash
# Bezpečná jednorázová nebo opakovaná synchronizace bcrypt účtů z BookStack DB do dochazka-sync.
# Neobsahuje žádná hesla ani nevypisuje hashe – čte přihlašovací údaje přímo z env proměnných bookstack_db.
set -euo pipefail

DB_CONTAINER="${BOOKSTACK_DB_CONTAINER:-bookstack_db}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

SQL="SELECT u.email, REPLACE(REPLACE(u.name, CHAR(9), ' '), CHAR(10), ' '), u.password, IF(EXISTS(SELECT 1 FROM role_user ru JOIN roles r ON r.id = ru.role_id WHERE ru.user_id = u.id AND r.system_name = 'admin'), 1, 0) FROM users u WHERE u.password IS NOT NULL AND u.password <> '' AND u.email <> '';"

cd "$PROJECT_DIR"
docker exec "$DB_CONTAINER" sh -c "mariadb -N -B -u\"\$MYSQL_USER\" -p\"\$MYSQL_PASSWORD\" \"\$MYSQL_DATABASE\" -e \"$SQL\"" \
  | docker compose run -T --rm dochazka-sync import-bookstack-users -
