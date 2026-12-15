LANGUAGE ?= en
SHOW_TRACE ?= 0
export LANGUAGE SHOW_TRACE
.PHONY: demo up play recording integration test lint model check down

COMPOSE := docker compose --progress quiet
# Include demo and test profiles so stopped containers release their volumes.
DOWN := docker compose --progress quiet --profile demo --profile tests down -v --remove-orphans
FGA_CLI := openfga/cli:v0.8.2@sha256:31a565d14d1c5ca8170d3a2225eb66517d9f490539967bcb3421613c5e2538a4

# Create local settings from the example.
.env:
	cp .env.example .env
	printf 'OPENFGA_PRESHARED_KEY=%s\n' "$$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" >> .env

# Start a clean stack and verify the scenarios. LANGUAGE defaults to en.
demo: up
	@$(MAKE) --no-print-directory play

# Reset lab volumes and wait for every service to be ready.
up: .env
	$(DOWN)
	$(COMPOSE) up -d --build --wait

# Replay the scenarios on the running stack. SHOW_TRACE=1 prints the Dutch trace.
play:
	@$(COMPOSE) run --rm -e LANGUAGE -e SHOW_TRACE demo

# Record the technical trace with VHS and generate a GIF with ffmpeg.
recording: up
	LANGUAGE=nl SHOW_TRACE=1 vhs demo/demo.tape
	grep -q "Alle scenario's gaven de uitkomst uit het ontwerp" demo/recording.txt
	! grep -E -q "Traceback|wijkt af van het ontwerp" demo/recording.txt
	ffmpeg -nostdin -y -loglevel error -i docs/beeld/demo.mp4 \
		-vf "fps=6,scale=1100:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=24:stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle" \
		docs/beeld/demo.gif

PYTEST := pytest -m integration -p no:cacheprovider

# Exercise the network boundary and OpenFGA recovery after store loss.
integration: .env
	$(DOWN)
	$(COMPOSE) up -d --build --wait
	ip=$$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' \
		$$($(COMPOSE) ps -q openfga)) && test -n "$$ip" && \
	$(COMPOSE) run --rm -e OPENFGA_IP=$$ip tests && \
	$(COMPOSE) run --rm -e OPENFGA_IP=$$ip -e DEMO_NETWORK_TEST=1 demo \
		$(PYTEST) tests/integration/test_network_boundary.py
	$(COMPOSE) run --rm -e STORE_LOSS_PHASE=before tests $(PYTEST) tests/integration/test_store_loss.py
	$(COMPOSE) restart openfga
	$(COMPOSE) up -d --wait openfga
	$(COMPOSE) run --rm -e STORE_LOSS_PHASE=after tests $(PYTEST) tests/integration/test_store_loss.py

# Run the unit tests on the host with uv.
test:
	uv run --all-extras pytest -m "not integration"

# Check formatting, lint and types with the same extras as CI.
lint:
	uv run --all-extras ruff check .
	uv run --all-extras ruff format --check .
	uv run --all-extras ty check src tests

# Run OpenFGA tests and compare the compiled model with the checked-in JSON.
model:
	docker run --rm -v "$(CURDIR)/openfga:/w:ro" $(FGA_CLI) model test --tests /w/model.fga.yaml
	docker run --rm -v "$(CURDIR)/openfga:/w:ro" $(FGA_CLI) model transform --file /w/model.fga \
		| diff - openfga/model.json

check: lint test model integration

# Stop the lab and delete its volumes, including any previous audit records.
down:
	OPENFGA_PRESHARED_KEY=$${OPENFGA_PRESHARED_KEY:-unused} $(DOWN)
