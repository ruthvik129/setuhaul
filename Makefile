# SetuHaul. Run `make setup` once, then `make dev`.
PY := backend/.venv/bin/python

.PHONY: setup backend web dev test integrity reset

setup:
	test -d backend/.venv || python3.12 -m venv backend/.venv
	backend/.venv/bin/pip install -q -e "backend[dev]"
	cd web && npm ci

backend:
	cd backend && set -a; [ -f .env ] && . ./.env; set +a; .venv/bin/uvicorn setuhaul.server:app --host 127.0.0.1 --port 8000

web:
	cd web && npm run dev

# API on :8000 and web on :3000 (Ctrl-C stops both)
dev:
	@trap 'kill 0' INT TERM EXIT; \
	(cd backend && set -a; [ -f .env ] && . ./.env; set +a; .venv/bin/uvicorn setuhaul.server:app --host 127.0.0.1 --port 8000) & \
	(cd web && npm run dev) & \
	wait

test:
	cd backend && .venv/bin/python -m pytest -q

# R3 race proof: separate processes, one free slot, exactly one winner. INTEGRITY_REPS=200 by default.
integrity:
	cd backend && .venv/bin/python -m pytest -q -k integrity -s

# Throw away the working database; the next `make backend` rebuilds it from data/seed.db.
reset:
	rm -f backend/data/setuhaul.db backend/data/setuhaul.db-wal backend/data/setuhaul.db-shm \
	      backend/data/sim.db backend/data/sim.db-wal backend/data/sim.db-shm
