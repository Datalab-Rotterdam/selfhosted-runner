.PHONY: build up down drain resume logs

build:
	docker compose --profile build build runner-image

up: build
	docker compose up -d --build coordinator

# stop coordinator AND deregister/remove all runners
down:
	docker compose stop coordinator
	docker compose run --rm coordinator --down
	docker compose down

drain:
	touch .runner-drain
	docker compose exec -T coordinator python3 -u -c 'from coordinator import wait_for_drain; wait_for_drain()'

resume:
	rm -f .runner-drain

logs:
	docker compose logs -f coordinator
